"""Experimental voice transport for existing sessions."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import tempfile
import time
import uuid
from asyncio import create_subprocess_exec
from collections.abc import AsyncIterator, Awaitable, Callable
from shutil import which as find_codex
from typing import Any, cast

from fastapi import APIRouter, FastAPI, HTTPException, Request, Response
from pydantic import BaseModel, Field

from omnigent.entities.conversation import Conversation, ConversationItem, MessageData
from omnigent.harnesses.codex_native.app_server import (
    CodexAppServerClient,
    CodexAppServerResponseError,
)
from omnigent.inner import _proc
from omnigent.inner.codex_executor import _clean_codex_env, _codex_cli_version
from omnigent.onboarding.harness_accounts import probe_harness_account
from omnigent.server.auth import LEVEL_EDIT, AuthProvider
from omnigent.server.machine_access import native_input_runs_on_host
from omnigent.server.routes._auth_helpers import (
    require_access_and_level,
    require_human_caller,
    require_user,
)
from omnigent.server.routes._machine_start import require_not_machine
from omnigent.server.routes._sessions.helpers import _session_status_from_cache
from omnigent.stores import ConversationStore
from omnigent.stores.permission_store import PermissionStore

_logger = logging.getLogger(__name__)
_IDLE_SECONDS = 900
_REPLY_START_SECONDS = 30
_AVAILABILITY_TTL = 30
_DISABLED_ENV_VALUES: frozenset[str] = frozenset({"0", "false", "no", "off"})
_availability_lock = asyncio.Lock()
_availability_cache: tuple[float, tuple[bool, str]] | None = None


def _voice_conversation_enabled() -> bool:
    raw = os.environ.get("OMNIGENT_VOICE_CONVERSATION")
    if raw is None:
        return True
    return raw.strip().lower() not in _DISABLED_ENV_VALUES


async def voice_availability() -> tuple[bool, str]:
    if not _voice_conversation_enabled():
        return False, "Voice conversation is disabled."
    global _availability_cache
    async with _availability_lock:
        now = time.monotonic()
        if _availability_cache and now < _availability_cache[0]:
            return _availability_cache[1]
        try:
            result = await _probe_voice_availability()
        except Exception:
            _logger.exception("Voice availability probe failed")
            result = False, "Could not check the Codex ChatGPT login."
        _availability_cache = time.monotonic() + _AVAILABILITY_TTL, result
        return result


async def _probe_voice_availability() -> tuple[bool, str]:
    codex = find_codex("codex")
    if not codex or (await _codex_cli_version(codex) or (0, 0, 0)) < (0, 170, 0):
        return False, "Voice conversation requires Codex 0.170.0 or newer."
    account = await asyncio.to_thread(probe_harness_account, "codex", codex_env=_clean_codex_env())
    if not account or account.get("kind") != "chatgpt":
        return False, "Voice conversation requires a Codex ChatGPT login."
    return True, ""


class VoiceOffer(BaseModel):
    sdp: str = Field(min_length=1, max_length=65536)


def message_text(item: ConversationItem) -> str:
    if not isinstance(item.data, MessageData) or item.data.is_meta:
        return ""
    return " ".join(
        block["text"] for block in item.data.content if isinstance(block.get("text"), str)
    )


def speakable_reply(text: str) -> str:
    """Keep speech short; the persisted chat carries the full answer."""
    clean = " ".join(re.sub(r"```.*?(?:```|$)", "", text, flags=re.DOTALL).split())
    if clean != " ".join(text.split()) or len(clean) > 600:
        clean = clean[:600].rstrip()
        return f"{clean} The full answer is in the chat.".strip()
    return clean


class VoiceCall:
    def __init__(
        self,
        session_id: str,
        user_id: str | None,
        store: ConversationStore,
        post: Callable[[str, str | None, str], Awaitable[Any]],
        permission_store: PermissionStore | None = None,
    ) -> None:
        self.id = uuid.uuid4().hex
        self.session_id = session_id
        self.user_id = user_id
        self.store = store
        self.post = post
        self.permission_store = permission_store
        self.client: CodexAppServerClient | None = None
        self.cwd: tempfile.TemporaryDirectory[str] | None = None
        self.task: asyncio.Task[None] | None = None
        self.answer: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        self.queue: asyncio.Queue[str] = asyncio.Queue()
        self.thread_id = ""
        self.last_activity = time.monotonic()

    async def rpc(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        assert self.client is not None
        return cast(
            dict[str, Any], await asyncio.wait_for(self.client.request(method, params), 15)
        )

    async def start(self, offer: str, prompt: str) -> str:
        env = _clean_codex_env()
        self.cwd = tempfile.TemporaryDirectory(prefix="omnigent-voice-")
        process = await create_subprocess_exec(
            "codex",
            "app-server",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env=env,
            cwd=self.cwd.name,
            limit=1024 * 1024,
            **_proc.spawn_kwargs(),
        )
        _proc.remember_process_group(process)
        self.client = CodexAppServerClient(stdio_process=process, client_name="omnigent-voice")
        await asyncio.wait_for(self.client.connect(), 15)
        result = await self.rpc(
            "thread/start", {"sandbox": "read-only", "approvalPolicy": "never", "ephemeral": True}
        )
        self.thread_id = result["result"]["thread"]["id"]
        self.task = asyncio.create_task(self.run())
        await self.rpc(
            "thread/realtime/start",
            {
                "threadId": self.thread_id,
                "version": "v3",
                "outputModality": "audio",
                "clientManagedHandoffs": True,
                "includeStartupContext": False,
                "transport": {"type": "webrtc", "sdp": offer},
                "prompt": prompt,
            },
        )
        return await asyncio.wait_for(self.answer, 30)

    async def stop(self) -> None:
        if self.thread_id and self.client is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(
                    self.rpc("thread/realtime/stop", {"threadId": self.thread_id}), 2
                )
        await self.close()

    async def close(self) -> None:
        if self.task is not None and self.task is not asyncio.current_task():
            if not self.task.done() and not self.task.cancelling():
                self.task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.task
        if self.client is not None:
            client, self.client = self.client, None
            with contextlib.suppress(Exception):
                await client.close()
        if self.cwd is not None:
            self.cwd.cleanup()
            self.cwd = None

    async def run(self) -> None:
        assert self.client is not None
        worker = asyncio.create_task(self.relay())
        events = self.client.iter_events()
        try:
            while not worker.done():
                remaining = _IDLE_SECONDS - (time.monotonic() - self.last_activity)
                if remaining <= 0:
                    return
                next_event = asyncio.ensure_future(anext(events))
                try:
                    done, _ = await asyncio.wait(
                        {next_event, worker},
                        timeout=remaining,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if worker in done:
                        worker.result()
                        return
                    if next_event not in done:
                        return
                    event = next_event.result()
                finally:
                    if not next_event.done():
                        next_event.cancel()
                        with contextlib.suppress(asyncio.CancelledError):
                            await next_event
                method = event.get("method")
                params = cast(dict[str, Any], event.get("params", {}))
                if params.get("threadId") != self.thread_id:
                    continue
                if method in {"thread/realtime/closed", "thread/realtime/error"}:
                    return
                if method == "thread/realtime/sdp" and not self.answer.done():
                    self.answer.set_result(params["sdp"])
                elif method == "turn/started":
                    with contextlib.suppress(CodexAppServerResponseError):
                        await self.rpc(
                            "turn/interrupt",
                            {"threadId": self.thread_id, "turnId": params["turn"]["id"]},
                        )
                elif method == "thread/realtime/itemAdded":
                    item = params.get("item", {})
                    if item.get("type") == "handoff_request":
                        transcript = item.get("input_transcript")
                        if (
                            isinstance(transcript, str)
                            and transcript.strip()
                            and not native_input_runs_on_host(transcript)
                        ):
                            self.last_activity = time.monotonic()
                            self.queue.put_nowait(transcript)
        except (TimeoutError, StopAsyncIteration):
            pass
        except Exception:
            _logger.exception("Voice conversation ended")
        finally:
            worker.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await worker
            if not self.answer.done():
                self.answer.set_exception(
                    RuntimeError("Voice connection closed before answering.")
                )
                self.answer.exception()
            await self.close()

    async def relay(self) -> None:
        while True:
            transcript = await self.queue.get()
            while True:
                conv = await asyncio.to_thread(self.store.get_conversation, self.session_id)
                if conv is None:
                    return
                if _session_status_from_cache(conv.id, conv.live_status) != "running":
                    break
                await asyncio.sleep(0.5)
            previous = await asyncio.to_thread(
                self.store.list_items, self.session_id, limit=1, order="desc"
            )
            baseline = previous.first_id
            result = await self.post(self.session_id, self.user_id, transcript)
            cursor = result.get("item_id")
            deadline = time.monotonic() + _REPLY_START_SECONDS
            ran = False
            while True:
                await asyncio.sleep(0.5)
                conv = await asyncio.to_thread(self.store.get_conversation, self.session_id)
                if conv is None:
                    return
                page = await asyncio.to_thread(
                    self.store.list_items,
                    self.session_id,
                    after=cursor or baseline,
                    limit=100,
                    type="message",
                )
                status = _session_status_from_cache(conv.id, conv.live_status)
                ran = ran or status == "running"
                if not cursor:
                    # Native sessions persist the transcript only when the harness consumes it.
                    matched = next(
                        (
                            item
                            for item in page.data
                            if isinstance(item.data, MessageData)
                            and item.data.role == "user"
                            and message_text(item).strip() == transcript.strip()
                        ),
                        None,
                    )
                    if matched is None:
                        if status == "failed" or time.monotonic() >= deadline:
                            await self.speak("The session did not receive the request.")
                            break
                        continue
                    cursor = matched.id
                    continue
                replies = []
                superseded = False
                for item in page.data:
                    if not isinstance(item.data, MessageData) or item.data.is_meta:
                        continue
                    if item.data.role == "user":
                        superseded = True
                        break
                    text = message_text(item)
                    if text:
                        replies.append(text)
                if status != "running":
                    if replies:
                        await self.speak(speakable_reply("\n".join(replies)))
                        break
                    if status == "failed" or superseded or ran or time.monotonic() >= deadline:
                        await self.speak("The session did not return a reply.")
                        break

    async def speak(self, text: str) -> None:
        await require_access_and_level(
            self.user_id,
            self.session_id,
            LEVEL_EDIT,
            self.permission_store,
            self.store,
        )
        await self.rpc("thread/realtime/appendSpeech", {"threadId": self.thread_id, "text": text})
        self.last_activity = time.monotonic()


def create_voice_router(
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None,
    auth_provider: AuthProvider | None,
) -> APIRouter:
    calls: dict[str, VoiceCall] = {}

    @contextlib.asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            await asyncio.gather(
                *(call.close() for call in list(calls.values())), return_exceptions=True
            )
            calls.clear()

    router = APIRouter(lifespan=lifespan)

    async def authorize(request: Request, session_id: str) -> tuple[str | None, Conversation]:
        require_human_caller(request, auth_provider, action="Starting a voice call")
        user = require_user(request, auth_provider)
        require_not_machine(request, user, "start a voice call")
        access = await require_access_and_level(
            user, session_id, LEVEL_EDIT, permission_store, conversation_store
        )
        conv = access.conversation or await asyncio.to_thread(
            conversation_store.get_conversation, session_id
        )
        if conv is None:
            raise HTTPException(404, "Session not found.")
        return user, conv

    @router.post("/sessions/{session_id}/voice")
    async def start_voice(request: Request, session_id: str, body: VoiceOffer) -> dict[str, str]:
        if not _voice_conversation_enabled():
            raise HTTPException(404, "Voice conversation is disabled.")
        user, conv = await authorize(request, session_id)
        available, reason = await voice_availability()
        if not available:
            raise HTTPException(503, reason)
        session_id = conv.id
        previous = calls.get(session_id)
        if previous is not None and (previous.task is None or not previous.task.done()):
            raise HTTPException(409, "This session already has a voice call.")
        call = VoiceCall(
            session_id,
            user,
            conversation_store,
            request.app.state.post_server_message,
            permission_store,
        )
        calls[session_id] = call
        try:
            page = await asyncio.to_thread(
                conversation_store.list_items, session_id, limit=6, order="desc", type="message"
            )
            context = "\n".join(message_text(item)[:1000] for item in reversed(page.data))
            answer = await call.start(
                body.sdp,
                "You are the voice interface to an Omnigent session, not an independent "
                "assistant. Use the handoff mechanism for every spoken user request, even "
                "if you already know the answer. Do not answer requests yourself. Wait for "
                "the session's reply and speak the reply it supplies. "
                f"Session: {conv.title}\nRecent messages:\n{context}",
            )
            assert call.task is not None

            def forget(_task: asyncio.Task[None]) -> None:
                if calls.get(session_id) is call:
                    calls.pop(session_id)

            call.task.add_done_callback(forget)
            return {"voice_id": call.id, "sdp": answer}
        except (Exception, asyncio.CancelledError) as error:
            await call.close()
            if calls.get(session_id) is call:
                calls.pop(session_id)
            if isinstance(error, asyncio.CancelledError):
                raise
            if isinstance(error, TimeoutError):
                reason = "Codex timed out while starting the voice call."
            elif isinstance(error, CodexAppServerResponseError):
                reason = f"Codex refused the voice call (RPC error {error.code})."
            else:
                reason = "Could not start the Codex voice conversation."
            raise HTTPException(503, reason) from error

    @router.delete("/sessions/{session_id}/voice/{voice_id}", status_code=204)
    async def end_voice(request: Request, session_id: str, voice_id: str) -> Response:
        user, conv = await authorize(request, session_id)
        call = calls.get(conv.id)
        if call is not None and call.id == voice_id and call.user_id == user:
            await call.stop()
            if calls.get(conv.id) is call:
                calls.pop(conv.id)
        return Response(status_code=204)

    return router
