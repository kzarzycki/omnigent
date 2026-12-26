"""Unit tests for host-side Codex realtime voice transport and capability probing."""

from __future__ import annotations

import asyncio
import contextlib
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from omnigent.host import connect as host_connect
from omnigent.host import voice as host_voice
from omnigent.host.frames import (
    HostVoiceEventFrame,
    HostVoiceSpeakFrame,
    HostVoiceStartFrame,
    HostVoiceStopFrame,
)
from omnigent.host.identity import HostIdentity
from tests._helpers.polling import poll_until_async

FAKE_CODEX_APP_SERVER = """
import json
import sys
from pathlib import Path

def emit(message):
    print(json.dumps(message), flush=True)

interrupted = set()
spoken = []
for line in sys.stdin:
    message = json.loads(line)
    method = message["method"]
    params = message.get("params", {})
    if method == "initialized":
        continue
    result = {}
    if method == "thread/start":
        result = {"thread": {"id": "voice-thread"}}
    elif method == "thread/realtime/start":
        assert params["version"] == "v3"
        assert params["clientManagedHandoffs"] is True
        assert params["outputModality"] == "audio"
        assert params["transport"] == {"type": "webrtc", "sdp": "offer"}
        if sys.argv[2] == "rpc_error":
            emit({"id": message["id"], "error": {"code": -32001, "message": "denied"}})
            continue
        emit({
            "method": "thread/realtime/sdp",
            "params": {"threadId": "voice-thread", "sdp": "answer"},
        })
        if sys.argv[2] == "relay":
            emit({
                "method": "thread/realtime/itemAdded",
                "params": {
                    "threadId": "voice-thread",
                    "item": {"type": "handoff_request", "input_transcript": "Hello"},
                },
            })
            emit({
                "method": "turn/started",
                "params": {"threadId": "voice-thread", "turn": {"id": "turn-1"}},
            })
    elif method == "turn/interrupt":
        interrupted.add(params["turnId"])
    elif method == "thread/realtime/appendSpeech":
        spoken.append(params["text"])
        assert interrupted == {"turn-1"}
        Path(sys.argv[1]).write_text("|".join(spoken))
        emit({"method": "thread/realtime/closed", "params": {"threadId": "voice-thread"}})
    emit({"id": message["id"], "result": result})
"""


def _install_fake_codex(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, mode: str):
    monkeypatch.setenv("HOST_VOICE_SECRET", "must-not-leak")
    original_spawn = asyncio.create_subprocess_exec
    processes: list[asyncio.subprocess.Process] = []
    proof = tmp_path / "spoken"

    async def spawn(*_args, **kwargs):
        assert "HOST_VOICE_SECRET" not in kwargs["env"]
        assert "OPENAI_API_KEY" not in kwargs["env"]
        assert not list(Path(kwargs["cwd"]).iterdir())
        process = await original_spawn(
            sys.executable, "-u", "-c", FAKE_CODEX_APP_SERVER, str(proof), mode, **kwargs
        )
        processes.append(process)
        return process

    monkeypatch.setattr(host_voice, "create_subprocess_exec", spawn)
    return processes, proof


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("codex_path", "version", "account", "expected"),
    [
        (None, (0, 171, 0), {"kind": "chatgpt"}, False),
        ("/usr/bin/codex", (0, 169, 9), {"kind": "chatgpt"}, False),
        ("/usr/bin/codex", (0, 170, 0), {"kind": "api_key"}, False),
        ("/usr/bin/codex", (0, 170, 0), None, False),
        ("/usr/bin/codex", (0, 170, 0), {"kind": "chatgpt"}, True),
    ],
)
async def test_probe_codex_voice_availability_matrix(
    codex_path, version, account, expected
) -> None:
    available, reason = await host_voice.probe_codex_voice_availability(
        find_codex_fn=lambda _name: codex_path,
        version_fn=AsyncMock(return_value=version),
        account_probe_fn=lambda _name, **_kwargs: account,
    )
    assert available is expected
    assert bool(reason) is not expected


@pytest.mark.asyncio
async def test_host_voice_manager_relay_interrupt_and_cleanup(monkeypatch, tmp_path) -> None:
    processes, proof = _install_fake_codex(monkeypatch, tmp_path, "relay")
    manager = host_voice.HostVoiceManager()
    events: list[HostVoiceEventFrame] = []

    async def on_event(event: HostVoiceEventFrame) -> None:
        events.append(event)

    start_result = await manager.handle_start(
        HostVoiceStartFrame(
            request_id="req-1",
            voice_id="voice-1",
            sdp="offer",
            prompt="Voice prompt",
            idle_timeout_s=30.0,
        ),
        on_event,
    )
    assert start_result.status == "ok"
    assert start_result.sdp == "answer"
    assert processes[0].pid in manager.active_pids()

    await poll_until_async(
        lambda: any(e.event == "handoff" and e.transcript == "Hello" for e in events),
        timeout_s=5,
    )
    speak_result = await manager.handle_speak(
        HostVoiceSpeakFrame(request_id="req-2", voice_id="voice-1", text="Hello back")
    )
    assert speak_result.status == "ok"

    await poll_until_async(lambda: any(e.event == "closed" for e in events), timeout_s=5)
    await asyncio.wait_for(processes[0].wait(), timeout=5)
    assert proof.read_text() == "Hello back"
    assert manager.active_pids() == set()


@pytest.mark.asyncio
async def test_host_voice_manager_stop_idle_and_close_all(monkeypatch, tmp_path) -> None:
    processes, _proof = _install_fake_codex(monkeypatch, tmp_path, "idle")
    manager = host_voice.HostVoiceManager()
    events: list[HostVoiceEventFrame] = []

    async def on_event(event: HostVoiceEventFrame) -> None:
        events.append(event)

    # Idle timeout triggers automatic cleanup and emits closed(idle_timeout).
    res = await manager.handle_start(
        HostVoiceStartFrame(
            request_id="req-idle",
            voice_id="voice-idle",
            sdp="offer",
            prompt="Voice prompt",
            idle_timeout_s=0.3,
        ),
        on_event,
    )
    assert res.status == "ok"
    await poll_until_async(
        lambda: any(
            e.voice_id == "voice-idle" and e.event == "closed" and e.reason == "idle_timeout"
            for e in events
        ),
        timeout_s=5,
    )
    await asyncio.wait_for(processes[0].wait(), timeout=5)

    # Explicit stop terminates subprocess cleanly.
    res2 = await manager.handle_start(
        HostVoiceStartFrame(
            request_id="req-stop",
            voice_id="voice-stop",
            sdp="offer",
            prompt="Voice prompt",
            idle_timeout_s=30.0,
        ),
        on_event,
    )
    assert res2.status == "ok"
    stop_res = await manager.handle_stop(
        HostVoiceStopFrame(request_id="req-s", voice_id="voice-stop")
    )
    assert stop_res.status == "ok"
    await asyncio.wait_for(processes[1].wait(), timeout=5)
    assert manager.active_pids() == set()

    # close_all() cleans up all active sessions on tunnel disconnect.
    res3 = await manager.handle_start(
        HostVoiceStartFrame(
            request_id="req-disc",
            voice_id="voice-disc",
            sdp="offer",
            prompt="Voice prompt",
            idle_timeout_s=30.0,
        ),
        on_event,
    )
    assert res3.status == "ok"
    await manager.close_all()
    await asyncio.wait_for(processes[2].wait(), timeout=5)
    assert manager.active_pids() == set()


@pytest.mark.asyncio
async def test_host_voice_manager_error_codes(monkeypatch, tmp_path) -> None:
    _install_fake_codex(monkeypatch, tmp_path, "rpc_error")
    manager = host_voice.HostVoiceManager()

    async def on_event(_event: HostVoiceEventFrame) -> None:
        pass

    rpc_res = await manager.handle_start(
        HostVoiceStartFrame(
            request_id="req-err",
            voice_id="voice-err",
            sdp="offer",
            prompt="Voice prompt",
        ),
        on_event,
    )
    assert rpc_res.status == "failed"
    assert rpc_res.error_code == "rpc_error"

    async def missing_codex(*_args, **_kwargs):
        raise FileNotFoundError("codex")

    monkeypatch.setattr(host_voice, "create_subprocess_exec", missing_codex)
    missing_res = await manager.handle_start(
        HostVoiceStartFrame(
            request_id="req-missing",
            voice_id="voice-missing",
            sdp="offer",
            prompt="Voice prompt",
        ),
        on_event,
    )
    assert missing_res.status == "failed"
    assert missing_res.error_code == "unavailable"


@pytest.mark.asyncio
async def test_host_process_voice_probe_caches_and_refreshes(monkeypatch, tmp_path) -> None:
    identity = HostIdentity(host_id="11111111111111111111111111111111", name="voice-box")
    process = host_connect.HostProcess(
        server_url="http://example.test",
        identity=identity,
        config_path=tmp_path / "config.yaml",
    )
    probe = AsyncMock(side_effect=[(True, ""), (False, "no login")])
    monkeypatch.setattr(host_connect, "probe_codex_voice_availability", probe)

    assert await process._probe_voice_available() is True
    # Cached hit does not re-probe.
    assert await process._probe_voice_available() is True
    assert probe.await_count == 1
    # Forced refresh bypasses TTL cache.
    assert await process._probe_voice_available(force=True) is False
    assert probe.await_count == 2


@pytest.mark.asyncio
async def test_host_voice_speak_returns_failed_when_client_closes_during_rpc() -> None:
    """Internal cancellation from client.close() returns failed instead of CancelledError."""
    manager = host_voice.HostVoiceManager()
    events: list[HostVoiceEventFrame] = []

    async def on_event(event: HostVoiceEventFrame) -> None:
        events.append(event)

    session = host_voice.HostVoiceSession("voice-race", idle_timeout_s=60.0, on_event=on_event)
    session.thread_id = "voice-thread"

    class _ClosingClient:
        async def request(self, _method: str, _params: dict[str, object]) -> dict[str, object]:
            # Mimics CodexAppServerClient.close() cancelling pending request futures.
            raise asyncio.CancelledError()

    session.client = _ClosingClient()  # type: ignore[assignment]
    manager._sessions["voice-race"] = session

    result = await manager.handle_speak(
        HostVoiceSpeakFrame(request_id="req-race", voice_id="voice-race", text="Hello")
    )
    assert result.status == "failed"
    assert result.error == "Could not deliver reply speech."


@pytest.mark.asyncio
async def test_host_readiness_loop_publishes_initial_voice_availability(
    monkeypatch, tmp_path
) -> None:
    """Readiness loop probes voice availability right after connect and publishes the frame."""
    from omnigent.host.frames import HostHarnessReadinessFrame, decode_host_frame

    identity = HostIdentity(host_id="22222222222222222222222222222222", name="voice-box")
    process = host_connect.HostProcess(
        server_url="http://example.test",
        identity=identity,
        config_path=tmp_path / "config.yaml",
    )
    process._configured_harnesses = {"codex-native": True}
    process._gateway_inference = {"codex-native": False}
    monkeypatch.setattr(
        host_connect,
        "probe_codex_voice_availability",
        AsyncMock(return_value=(True, "")),
    )

    sent: list[str] = []
    first_send = asyncio.Event()

    class _RecordingWS:
        async def send(self, data: str) -> None:
            sent.append(data)
            first_send.set()

    task = asyncio.create_task(process._harness_readiness_loop(_RecordingWS()))  # type: ignore[arg-type]
    try:
        await asyncio.wait_for(first_send.wait(), timeout=2.0)
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    assert len(sent) == 1
    frame = decode_host_frame(sent[0])
    assert isinstance(frame, HostHarnessReadinessFrame)
    assert frame.voice_available is True
    assert process._voice_available is True


@pytest.mark.asyncio
async def test_host_voice_manager_enforces_concurrent_session_limit() -> None:
    """Starting a session past _MAX_CONCURRENT_SESSIONS returns unavailable."""
    manager = host_voice.HostVoiceManager()

    async def on_event(_event: HostVoiceEventFrame) -> None:
        return None

    for idx in range(host_voice._MAX_CONCURRENT_SESSIONS):
        vid = f"active-{idx}"
        manager._sessions[vid] = host_voice.HostVoiceSession(
            vid, idle_timeout_s=60.0, on_event=on_event
        )

    result = await manager.handle_start(
        HostVoiceStartFrame(
            request_id="req-cap",
            voice_id="voice-over-cap",
            sdp="offer",
            prompt="Voice prompt",
        ),
        on_event,
    )
    assert result.status == "failed"
    assert result.error_code == "unavailable"


@pytest.mark.asyncio
async def test_host_dispatch_unavailable_invalidates_voice_probe_cache(
    monkeypatch, tmp_path
) -> None:
    """An unavailable voice_start result clears the host's cached voice availability."""
    from omnigent.host.frames import HostVoiceStartResultFrame, decode_host_frame

    identity = HostIdentity(host_id="33333333333333333333333333333333", name="voice-box")
    process = host_connect.HostProcess(
        server_url="http://example.test",
        identity=identity,
        config_path=tmp_path / "config.yaml",
    )
    process._voice_probe_cache = (9999999999.0, True)
    monkeypatch.setattr(
        process._voice_manager,
        "handle_start",
        AsyncMock(
            return_value=HostVoiceStartResultFrame(
                request_id="req-unavail",
                voice_id="voice-unavail",
                status="failed",
                error="Voice conversation requires Codex 0.170.0 or newer.",
                error_code="unavailable",
            )
        ),
    )

    sent: list[str] = []

    class _RecordingWS:
        async def send(self, data: str) -> None:
            sent.append(data)

    await process._dispatch_host_frame(
        _RecordingWS(),  # type: ignore[arg-type]
        HostVoiceStartFrame(
            request_id="req-unavail",
            voice_id="voice-unavail",
            sdp="offer",
            prompt="Voice prompt",
        ),
    )
    assert process._voice_probe_cache is None
    assert len(sent) == 1
    reply = decode_host_frame(sent[0])
    assert isinstance(reply, HostVoiceStartResultFrame)
    assert reply.error_code == "unavailable"


@pytest.mark.asyncio
async def test_host_reconnect_hello_preserves_cached_voice_availability(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A reconnecting host includes its cached voice_available in HostHelloFrame."""
    from omnigent.host.frames import HostHelloFrame, decode_host_frame

    identity = HostIdentity(host_id="44444444444444444444444444444444", name="voice-box")
    process = host_connect.HostProcess(
        server_url="http://example.test",
        identity=identity,
        config_path=tmp_path / "config.yaml",
    )
    # Match a reconnecting host whose initial capability discovery already ran,
    # avoiding real host CLI probes and a leaked model-options prewarm task.
    process._capabilities_initialized = True
    monkeypatch.setattr(process, "_ensure_model_options_prewarm", lambda: None)
    process._voice_available = True
    process._configured_harnesses = {"codex-native": True}
    process._gateway_inference = {"codex-native": False}

    sent: list[str] = []

    class _DisconnectTunnel:
        async def send(self, data: str) -> None:
            sent.append(data)

        async def recv(self) -> str:
            raise ConnectionError("disconnect after hello")

    with pytest.raises(ConnectionError, match="disconnect after hello"):
        await process._serve_frames(_DisconnectTunnel())  # type: ignore[arg-type]

    assert sent
    hello = decode_host_frame(sent[0])
    assert isinstance(hello, HostHelloFrame)
    assert hello.voice_available is True
