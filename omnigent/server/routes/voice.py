"""Experimental voice transport for existing sessions."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import secrets
import tempfile
import time
import uuid
from asyncio import create_subprocess_exec
from collections.abc import AsyncIterator, Awaitable, Callable
from shutil import which as find_codex
from typing import TYPE_CHECKING, Any, cast

from fastapi import APIRouter, FastAPI, HTTPException, Request, Response
from pydantic import BaseModel, Field

from omnigent.entities.conversation import Conversation, ConversationItem, MessageData
from omnigent.host.frames import (
    HostVoiceEventFrame,
    HostVoiceSpeakFrame,
    HostVoiceSpeakResultFrame,
    HostVoiceStartFrame,
    HostVoiceStartResultFrame,
    HostVoiceStopFrame,
    HostVoiceStopResultFrame,
    encode_host_frame,
)
from omnigent.host.voice import load_codex_app_server, probe_codex_voice_availability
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

if TYPE_CHECKING:
    from omnigent.harnesses.codex_native.app_server import CodexAppServerClient
    from omnigent.server.host_registry import HostConnection, HostRegistry

_logger = logging.getLogger(__name__)
_IDLE_SECONDS = 900
_REPLY_START_SECONDS = 30
_AVAILABILITY_TTL = 30
_HOST_VOICE_START_TIMEOUT_S = 45.0
_HOST_VOICE_SPEAK_TIMEOUT_S = 15.0
_HOST_VOICE_STOP_TIMEOUT_S = 5.0
_DISABLED_ENV_VALUES: frozenset[str] = frozenset({"0", "false", "no", "off"})
_availability_lock = asyncio.Lock()
_availability_cache: tuple[float, tuple[bool, str]] | None = None


def _voice_conversation_enabled() -> bool:
    raw = os.environ.get("OMNIGENT_VOICE_CONVERSATION")
    if raw is None:
        return True
    return raw.strip().lower() not in _DISABLED_ENV_VALUES


async def voice_availability(
    *,
    user_id: str | None = None,
    host_registry: HostRegistry | None = None,
    auth_enabled: bool = False,
) -> tuple[bool, str]:
    if not _voice_conversation_enabled():
        return False, "Voice conversation is disabled."
    if host_registry is not None and host_registry.voice_capable_hosts_for_user(
        user_id,
        auth_enabled=auth_enabled,
    ):
        return True, ""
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
    return await probe_codex_voice_availability(
        find_codex_fn=find_codex,
        version_fn=_codex_cli_version,
        account_probe_fn=probe_harness_account,
    )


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
        app_server = await load_codex_app_server()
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
        self.client = app_server.CodexAppServerClient(
            stdio_process=process, client_name="omnigent-voice"
        )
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
                    from omnigent.harnesses.codex_native.app_server import (
                        CodexAppServerResponseError,
                    )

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

    async def _send_speech(self, text: str) -> None:
        await self.rpc("thread/realtime/appendSpeech", {"threadId": self.thread_id, "text": text})

    async def speak(self, text: str) -> None:
        await require_access_and_level(
            self.user_id,
            self.session_id,
            LEVEL_EDIT,
            self.permission_store,
            self.store,
        )
        await self._send_speech(text)
        self.last_activity = time.monotonic()


class HostVoiceStartError(RuntimeError):
    """Structured failure reported by a host while starting a voice session."""

    def __init__(self, error_code: str, message: str) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.message = message


class HostVoiceCall(VoiceCall):
    """Voice call whose Codex realtime session runs on a user's online host runner."""

    def __init__(
        self,
        session_id: str,
        user_id: str | None,
        store: ConversationStore,
        post: Callable[[str, str | None, str], Awaitable[Any]],
        host_registry: HostRegistry,
        host_conn: HostConnection,
        permission_store: PermissionStore | None = None,
    ) -> None:
        super().__init__(session_id, user_id, store, post, permission_store)
        self._host_registry = host_registry
        self._host_conn = host_conn
        self._events: asyncio.Queue[HostVoiceEventFrame] = asyncio.Queue()
        self._started_on_host = False
        self._stop_sent = False

    async def start(self, offer: str, prompt: str) -> str:
        # Register the event queue before sending start so early handoff/closed
        # frames emitted immediately after SDP answer are buffered in order.
        self._host_conn.voice_events[self.id] = self._events
        request_id = secrets.token_hex(8)
        future: asyncio.Future[HostVoiceStartResultFrame] = (
            asyncio.get_running_loop().create_future()
        )
        self._host_conn.pending_voice_starts[request_id] = future
        try:
            self._host_registry.send_text(
                self._host_conn,
                encode_host_frame(
                    HostVoiceStartFrame(
                        request_id=request_id,
                        voice_id=self.id,
                        sdp=offer,
                        prompt=prompt,
                        idle_timeout_s=float(_IDLE_SECONDS),
                    )
                ),
            )
            self._started_on_host = True
            result = await asyncio.wait_for(future, timeout=_HOST_VOICE_START_TIMEOUT_S)
        except BaseException:
            if self._host_conn.voice_events.get(self.id) is self._events:
                self._host_conn.voice_events.pop(self.id, None)
            raise
        finally:
            self._host_conn.pending_voice_starts.pop(request_id, None)
        if result.status != "ok" or not result.sdp:
            self._started_on_host = False
            if self._host_conn.voice_events.get(self.id) is self._events:
                self._host_conn.voice_events.pop(self.id, None)
            raise HostVoiceStartError(
                result.error_code or "failed",
                result.error or "Could not start the Codex voice conversation.",
            )
        self.task = asyncio.create_task(self.run())
        return result.sdp

    async def _send_speech(self, text: str) -> None:
        request_id = secrets.token_hex(8)
        future: asyncio.Future[HostVoiceSpeakResultFrame] = (
            asyncio.get_running_loop().create_future()
        )
        self._host_conn.pending_voice_speaks[request_id] = future
        try:
            self._host_registry.send_text(
                self._host_conn,
                encode_host_frame(
                    HostVoiceSpeakFrame(
                        request_id=request_id,
                        voice_id=self.id,
                        text=text,
                    )
                ),
            )
            result = await asyncio.wait_for(future, timeout=_HOST_VOICE_SPEAK_TIMEOUT_S)
        finally:
            self._host_conn.pending_voice_speaks.pop(request_id, None)
        if result.status != "ok":
            raise RuntimeError(result.error or "Could not deliver reply speech.")

    async def stop(self) -> None:
        if self._started_on_host and not self._stop_sent:
            self._stop_sent = True
            self._started_on_host = False
            request_id = secrets.token_hex(8)
            future: asyncio.Future[HostVoiceStopResultFrame] = (
                asyncio.get_running_loop().create_future()
            )
            self._host_conn.pending_voice_stops[request_id] = future
            try:
                self._host_registry.send_text(
                    self._host_conn,
                    encode_host_frame(HostVoiceStopFrame(request_id=request_id, voice_id=self.id)),
                )
                with contextlib.suppress(TimeoutError, ConnectionError):
                    await asyncio.wait_for(future, timeout=_HOST_VOICE_STOP_TIMEOUT_S)
            except ConnectionError:
                pass
            finally:
                self._host_conn.pending_voice_stops.pop(request_id, None)
        await self.close()

    async def close(self) -> None:
        if self.task is not None and self.task is not asyncio.current_task():
            if not self.task.done() and not self.task.cancelling():
                self.task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.task
        if self._started_on_host and not self._stop_sent:
            self._stop_sent = True
            self._started_on_host = False
            with contextlib.suppress(ConnectionError):
                self._host_registry.send_text(
                    self._host_conn,
                    encode_host_frame(
                        HostVoiceStopFrame(request_id=secrets.token_hex(8), voice_id=self.id)
                    ),
                )
        if self._host_conn.voice_events.get(self.id) is self._events:
            self._host_conn.voice_events.pop(self.id, None)

    async def run(self) -> None:
        worker = asyncio.create_task(self.relay())
        try:
            while not worker.done():
                remaining = _IDLE_SECONDS - (time.monotonic() - self.last_activity)
                if remaining <= 0:
                    return
                next_event = asyncio.ensure_future(self._events.get())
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
                if event.event == "closed":
                    self._started_on_host = False
                    return
                if event.event == "handoff":
                    transcript = event.transcript
                    if (
                        isinstance(transcript, str)
                        and transcript.strip()
                        and not native_input_runs_on_host(transcript)
                    ):
                        self.last_activity = time.monotonic()
                        self.queue.put_nowait(transcript)
        except asyncio.CancelledError:
            raise
        except Exception:
            _logger.exception("Host voice conversation ended")
        finally:
            worker.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await worker
            await self.close()


def _safe_start_error_reason(error: BaseException) -> str:
    from omnigent.harnesses.codex_native.app_server import CodexAppServerResponseError

    if isinstance(error, TimeoutError):
        return "Codex timed out while starting the voice call."
    if isinstance(error, CodexAppServerResponseError):
        return f"Codex refused the voice call (RPC error {error.code})."
    if isinstance(error, HostVoiceStartError):
        if error.error_code == "timeout":
            return "Codex timed out while starting the voice call."
        if error.error_code == "rpc_error":
            return error.message
        if error.error_code == "unavailable":
            return error.message
        return "Could not start the Codex voice conversation."
    if isinstance(error, ConnectionError):
        return "The voice host disconnected while starting the call."
    return "Could not start the Codex voice conversation."


def create_voice_router(
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None,
    auth_provider: AuthProvider | None,
    *,
    host_registry: HostRegistry | None = None,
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
        session_id = conv.id
        candidates = (
            host_registry.voice_capable_hosts_for_user(
                user,
                auth_enabled=auth_provider is not None,
                preferred_host_id=conv.host_id,
            )
            if host_registry is not None
            else []
        )
        if not candidates:
            available, reason = await voice_availability()
            if not available:
                raise HTTPException(503, reason)
        previous = calls.get(session_id)
        if previous is not None and (previous.task is None or not previous.task.done()):
            raise HTTPException(409, "This session already has a voice call.")
        page = await asyncio.to_thread(
            conversation_store.list_items, session_id, limit=6, order="desc", type="message"
        )
        previous = calls.get(session_id)
        if previous is not None and (previous.task is None or not previous.task.done()):
            raise HTTPException(409, "This session already has a voice call.")
        context = "\n".join(message_text(item)[:1000] for item in reversed(page.data))
        prompt = (
            "You are the voice interface to an Omnigent session, not an independent "
            "assistant. Use the handoff mechanism for every spoken user request, even "
            "if you already know the answer. Do not answer requests yourself. Wait for "
            "the session's reply and speak the reply it supplies. "
            f"Session: {conv.title}\nRecent messages:\n{context}"
        )

        last_error: BaseException | None = None
        if candidates:
            assert host_registry is not None
            for host_conn in candidates:
                call: VoiceCall = HostVoiceCall(
                    session_id,
                    user,
                    conversation_store,
                    request.app.state.post_server_message,
                    host_registry,
                    host_conn,
                    permission_store,
                )
                calls[session_id] = call
                try:
                    answer = await call.start(body.sdp, prompt)
                    assert call.task is not None

                    def forget(_task: asyncio.Task[None], active_call: VoiceCall = call) -> None:
                        if calls.get(session_id) is active_call:
                            calls.pop(session_id)

                    call.task.add_done_callback(forget)
                    return {"voice_id": call.id, "sdp": answer}
                except (Exception, asyncio.CancelledError) as error:
                    await call.close()
                    if calls.get(session_id) is call:
                        calls.pop(session_id)
                    if isinstance(error, asyncio.CancelledError):
                        raise
                    last_error = error
                    retryable_host_error = isinstance(error, ConnectionError) or (
                        isinstance(error, HostVoiceStartError)
                        and error.error_code == "unavailable"
                    )
                    if retryable_host_error:
                        continue
                    raise HTTPException(503, _safe_start_error_reason(error)) from error

            # All online hosts were unavailable or disconnected; try server-local fallback.
            local_available, _local_reason = await voice_availability()
            if not local_available:
                assert last_error is not None
                raise HTTPException(503, _safe_start_error_reason(last_error)) from last_error
            previous = calls.get(session_id)
            if previous is not None and (previous.task is None or not previous.task.done()):
                raise HTTPException(409, "This session already has a voice call.")

        local_call = VoiceCall(
            session_id,
            user,
            conversation_store,
            request.app.state.post_server_message,
            permission_store,
        )
        calls[session_id] = local_call
        try:
            answer = await local_call.start(body.sdp, prompt)
            assert local_call.task is not None

            def forget_local(_task: asyncio.Task[None]) -> None:
                if calls.get(session_id) is local_call:
                    calls.pop(session_id)

            local_call.task.add_done_callback(forget_local)
            return {"voice_id": local_call.id, "sdp": answer}
        except (Exception, asyncio.CancelledError) as error:
            await local_call.close()
            if calls.get(session_id) is local_call:
                calls.pop(session_id)
            if isinstance(error, asyncio.CancelledError):
                raise
            raise HTTPException(503, _safe_start_error_reason(error)) from error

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
