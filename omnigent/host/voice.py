"""Host-side Codex realtime voice session transport and availability probe."""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import logging
import tempfile
import time
from asyncio import create_subprocess_exec
from collections.abc import Awaitable, Callable
from shutil import which as find_codex
from typing import TYPE_CHECKING, Any, cast

from omnigent.host.frames import (
    HostVoiceEventFrame,
    HostVoiceSpeakFrame,
    HostVoiceSpeakResultFrame,
    HostVoiceStartFrame,
    HostVoiceStartResultFrame,
    HostVoiceStopFrame,
    HostVoiceStopResultFrame,
)
from omnigent.inner import _proc
from omnigent.inner.codex_executor import _clean_codex_env, _codex_cli_version
from omnigent.onboarding.harness_accounts import probe_harness_account

if TYPE_CHECKING:
    from omnigent.harnesses.codex_native.app_server import CodexAppServerClient

_logger = logging.getLogger(__name__)

_MIN_CODEX_VOICE_VERSION = (0, 170, 0)
_MAX_CONCURRENT_SESSIONS = 8
_MAX_SDP_CHARS = 65536
_MAX_IDLE_TIMEOUT_S = 3600.0
_RPC_TIMEOUT_S = 15.0
_CONNECT_TIMEOUT_S = 15.0
_SDP_ANSWER_TIMEOUT_S = 30.0
_STOP_RPC_TIMEOUT_S = 2.0


async def load_codex_app_server() -> Any:
    """The Codex client module, loaded for a call rather than when the server or host starts.

    Off the event loop: importing it reads files.
    """
    return await asyncio.to_thread(
        importlib.import_module, "omnigent.harnesses.codex_native.app_server"
    )


async def probe_codex_voice_availability(
    *,
    find_codex_fn: Callable[[str], str | None] = find_codex,
    version_fn: Callable[[str], Awaitable[tuple[int, int, int] | None]] = _codex_cli_version,
    account_probe_fn: Callable[..., Any] = probe_harness_account,
) -> tuple[bool, str]:
    """Check whether this machine has Codex >= 0.170.0 and a ChatGPT login."""
    codex = find_codex_fn("codex")
    if not codex or (await version_fn(codex) or (0, 0, 0)) < _MIN_CODEX_VOICE_VERSION:
        return False, "Voice conversation requires Codex 0.170.0 or newer."
    account = await asyncio.to_thread(account_probe_fn, "codex", codex_env=_clean_codex_env())
    if not account or account.get("kind") != "chatgpt":
        return False, "Voice conversation requires a Codex ChatGPT login."
    return True, ""


class HostVoiceSession:
    """One host-owned ``codex app-server`` realtime voice call."""

    def __init__(
        self,
        voice_id: str,
        *,
        idle_timeout_s: float,
        on_event: Callable[[HostVoiceEventFrame], Awaitable[None]],
        on_done: Callable[[str], None] | None = None,
    ) -> None:
        self.voice_id = voice_id
        self.idle_timeout_s = idle_timeout_s
        self._on_event = on_event
        self._on_done = on_done
        self.process: asyncio.subprocess.Process | None = None
        self.client: CodexAppServerClient | None = None
        self.cwd: tempfile.TemporaryDirectory[str] | None = None
        self.task: asyncio.Task[None] | None = None
        self.answer: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        self.thread_id = ""
        self.last_activity = time.monotonic()
        self._closed_notified = False
        self._closed = False

    async def rpc(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if self.client is None:
            raise RuntimeError("Voice session is not connected.")
        try:
            return cast(
                dict[str, Any],
                await asyncio.wait_for(self.client.request(method, params), _RPC_TIMEOUT_S),
            )
        except asyncio.CancelledError:
            # CodexAppServerClient.close() cancels pending request futures; only
            # propagate when our own task was actually cancelled.
            task = asyncio.current_task()
            if task is not None and task.cancelling() > 0:
                raise
            raise RuntimeError("Voice session closed during RPC.") from None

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
        self.process = process
        self.client = app_server.CodexAppServerClient(
            stdio_process=process, client_name="omnigent-voice"
        )
        await asyncio.wait_for(self.client.connect(), _CONNECT_TIMEOUT_S)
        result = await self.rpc(
            "thread/start",
            {"sandbox": "read-only", "approvalPolicy": "never", "ephemeral": True},
        )
        self.thread_id = result["result"]["thread"]["id"]
        self.task = asyncio.create_task(self._run(), name=f"host-voice:{self.voice_id}")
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
        return await asyncio.wait_for(self.answer, _SDP_ANSWER_TIMEOUT_S)

    async def speak(self, text: str) -> None:
        if not self.thread_id or self.client is None:
            raise RuntimeError("Voice session is closed.")
        await self.rpc("thread/realtime/appendSpeech", {"threadId": self.thread_id, "text": text})
        self.last_activity = time.monotonic()

    async def stop(self) -> None:
        self._closed_notified = True
        if self.thread_id and self.client is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(
                    self.rpc("thread/realtime/stop", {"threadId": self.thread_id}),
                    _STOP_RPC_TIMEOUT_S,
                )
        await self.close(notify=False)

    async def close(self, *, notify: bool = False, reason: str = "closed") -> None:
        task = self.task
        if task is not None and task is not asyncio.current_task():
            if not task.done() and not task.cancelling():
                task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        if self.client is not None:
            client, self.client = self.client, None
            with contextlib.suppress(Exception):
                await client.close()
        self.process = None
        if self.cwd is not None:
            cwd, self.cwd = self.cwd, None
            with contextlib.suppress(Exception):
                cwd.cleanup()
        if not self._closed:
            self._closed = True
            if self._on_done is not None:
                self._on_done(self.voice_id)
        if notify and not self._closed_notified:
            self._closed_notified = True
            with contextlib.suppress(Exception):
                await self._on_event(
                    HostVoiceEventFrame(voice_id=self.voice_id, event="closed", reason=reason)
                )

    async def _run(self) -> None:
        assert self.client is not None
        events = self.client.iter_events()
        close_reason = "closed"
        try:
            while True:
                remaining = self.idle_timeout_s - (time.monotonic() - self.last_activity)
                if remaining <= 0:
                    close_reason = "idle_timeout"
                    return
                event = await asyncio.wait_for(anext(events), timeout=remaining)
                method = event.get("method")
                params = cast(dict[str, Any], event.get("params", {}))
                if params.get("threadId") != self.thread_id:
                    continue
                if method in {"thread/realtime/closed", "thread/realtime/error"}:
                    close_reason = "error" if method == "thread/realtime/error" else "closed"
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
                        if isinstance(transcript, str) and transcript.strip():
                            self.last_activity = time.monotonic()
                            await self._on_event(
                                HostVoiceEventFrame(
                                    voice_id=self.voice_id,
                                    event="handoff",
                                    transcript=transcript,
                                )
                            )
        except TimeoutError:
            close_reason = "idle_timeout"
        except StopAsyncIteration:
            close_reason = "closed"
        except asyncio.CancelledError:
            raise
        except Exception:
            close_reason = "error"
            _logger.exception("Host voice conversation %s ended with error", self.voice_id)
        finally:
            if not self.answer.done():
                self.answer.set_exception(
                    RuntimeError("Voice connection closed before answering.")
                )
                self.answer.exception()
            await self.close(notify=True, reason=close_reason)


class HostVoiceManager:
    """Manages active Codex realtime voice sessions on one host daemon."""

    def __init__(self) -> None:
        self._sessions: dict[str, HostVoiceSession] = {}
        self._starting: dict[str, asyncio.Task[str]] = {}

    def active_pids(self) -> set[int]:
        """Return PIDs of live ``codex app-server`` voice subprocesses for orphan-reaper safety."""
        pids: set[int] = set()
        for session in self._sessions.values():
            proc = session.process
            if proc is not None and proc.returncode is None:
                pids.add(proc.pid)
        return pids

    def _forget(self, voice_id: str, session: HostVoiceSession) -> None:
        if self._sessions.get(voice_id) is session:
            self._sessions.pop(voice_id, None)

    async def handle_start(
        self,
        frame: HostVoiceStartFrame,
        on_event: Callable[[HostVoiceEventFrame], Awaitable[None]],
    ) -> HostVoiceStartResultFrame:
        app_server = await load_codex_app_server()
        if not frame.sdp or len(frame.sdp) > _MAX_SDP_CHARS:
            return HostVoiceStartResultFrame(
                request_id=frame.request_id,
                voice_id=frame.voice_id,
                status="failed",
                error="Invalid voice SDP offer.",
                error_code="failed",
            )
        if frame.voice_id in self._sessions or frame.voice_id in self._starting:
            return HostVoiceStartResultFrame(
                request_id=frame.request_id,
                voice_id=frame.voice_id,
                status="failed",
                error="Voice session id is already active.",
                error_code="failed",
            )
        if len(self._sessions) >= _MAX_CONCURRENT_SESSIONS:
            return HostVoiceStartResultFrame(
                request_id=frame.request_id,
                voice_id=frame.voice_id,
                status="failed",
                error="Host has reached its concurrent voice session limit.",
                error_code="unavailable",
            )
        idle_timeout_s = min(max(frame.idle_timeout_s, 0.1), _MAX_IDLE_TIMEOUT_S)
        session = HostVoiceSession(
            frame.voice_id,
            idle_timeout_s=idle_timeout_s,
            on_event=on_event,
        )
        session._on_done = lambda vid, s=session: self._forget(vid, s)
        self._sessions[frame.voice_id] = session
        start_task = asyncio.create_task(
            session.start(frame.sdp, frame.prompt),
            name=f"host-voice-start:{frame.voice_id}",
        )
        self._starting[frame.voice_id] = start_task
        try:
            answer = await start_task
            return HostVoiceStartResultFrame(
                request_id=frame.request_id,
                voice_id=frame.voice_id,
                status="ok",
                sdp=answer,
            )
        except FileNotFoundError:
            await session.close(notify=False)
            return HostVoiceStartResultFrame(
                request_id=frame.request_id,
                voice_id=frame.voice_id,
                status="failed",
                error="Voice conversation requires Codex 0.170.0 or newer.",
                error_code="unavailable",
            )
        except TimeoutError:
            await session.close(notify=False)
            return HostVoiceStartResultFrame(
                request_id=frame.request_id,
                voice_id=frame.voice_id,
                status="failed",
                error="Codex timed out while starting the voice call.",
                error_code="timeout",
            )
        except app_server.CodexAppServerResponseError as exc:
            await session.close(notify=False)
            return HostVoiceStartResultFrame(
                request_id=frame.request_id,
                voice_id=frame.voice_id,
                status="failed",
                error=f"Codex refused the voice call (RPC error {exc.code}).",
                error_code="rpc_error",
            )
        except asyncio.CancelledError:
            await session.close(notify=False)
            return HostVoiceStartResultFrame(
                request_id=frame.request_id,
                voice_id=frame.voice_id,
                status="failed",
                error="Voice call start was cancelled.",
                error_code="failed",
            )
        except Exception:
            _logger.exception("Failed to start host voice session %s", frame.voice_id)
            await session.close(notify=False)
            return HostVoiceStartResultFrame(
                request_id=frame.request_id,
                voice_id=frame.voice_id,
                status="failed",
                error="Could not start the Codex voice conversation.",
                error_code="failed",
            )
        finally:
            if self._starting.get(frame.voice_id) is start_task:
                self._starting.pop(frame.voice_id, None)

    async def handle_speak(self, frame: HostVoiceSpeakFrame) -> HostVoiceSpeakResultFrame:
        session = self._sessions.get(frame.voice_id)
        if session is None:
            return HostVoiceSpeakResultFrame(
                request_id=frame.request_id,
                voice_id=frame.voice_id,
                status="failed",
                error="Voice session is not active.",
            )
        try:
            await session.speak(frame.text)
            return HostVoiceSpeakResultFrame(
                request_id=frame.request_id,
                voice_id=frame.voice_id,
                status="ok",
            )
        except Exception:
            _logger.exception("Host voice speak failed for %s", frame.voice_id)
            return HostVoiceSpeakResultFrame(
                request_id=frame.request_id,
                voice_id=frame.voice_id,
                status="failed",
                error="Could not deliver reply speech.",
            )

    async def handle_stop(self, frame: HostVoiceStopFrame) -> HostVoiceStopResultFrame:
        start_task = self._starting.pop(frame.voice_id, None)
        if start_task is not None and not start_task.done():
            start_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await start_task
        session = self._sessions.pop(frame.voice_id, None)
        if session is not None:
            await session.stop()
        return HostVoiceStopResultFrame(
            request_id=frame.request_id,
            voice_id=frame.voice_id,
            status="ok",
        )

    async def close_all(self) -> None:
        """Stop and clean up all active or starting voice sessions."""
        starting = list(self._starting.values())
        self._starting.clear()
        for task in starting:
            if not task.done():
                task.cancel()
        if starting:
            await asyncio.gather(*starting, return_exceptions=True)
        sessions = list(self._sessions.values())
        self._sessions.clear()
        if sessions:
            await asyncio.gather(
                *(session.close(notify=False) for session in sessions),
                return_exceptions=True,
            )
