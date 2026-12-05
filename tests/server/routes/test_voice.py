"""Voice route with a fake app-server speaking newline-delimited JSON-RPC."""

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import httpx
import pytest
from fastapi import FastAPI

from omnigent.entities.conversation import ConversationItem, MessageData
from omnigent.entities.pagination import PagedList
from omnigent.host import voice as host_voice
from omnigent.host.frames import (
    CAP_VOICE_CONVERSATION,
    HostHelloFrame,
    HostVoiceEventFrame,
    HostVoiceSpeakFrame,
    HostVoiceStartFrame,
    HostVoiceStartResultFrame,
    HostVoiceStopFrame,
    HostVoiceStopResultFrame,
    decode_host_frame,
)
from omnigent.server.app import create_app
from omnigent.server.auth import AuthProvider
from omnigent.server.host_registry import HostConnection, HostRegistry, deliver_voice_event
from omnigent.server.routes import voice
from tests._helpers.polling import poll_until_async
from tests.server.helpers import create_test_agent

FAKE_SERVER = """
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
    if method == "initialize":
        assert params["capabilities"]["experimentalApi"] is True
    if method == "thread/start":
        result = {"thread": {"id": "voice-thread"}}
    if method == "thread/realtime/start":
        assert params["version"] == "v3"
        assert params["clientManagedHandoffs"] is True
        assert "handoff mechanism for every spoken user request" in params["prompt"]
        assert params["outputModality"] == "audio"
        assert params["transport"] == {"type": "webrtc", "sdp": "offer"}
        emit({"method": "thread/realtime/sdp",
              "params": {"threadId": "voice-thread", "sdp": "answer"}})
        if sys.argv[2] == "relay":
            for index, transcript in enumerate(("Hello", "Again"), 1):
                emit({"method": "thread/realtime/itemAdded", "params": {
                    "threadId": "voice-thread",
                    "item": {"type": "handoff_request", "input_transcript": transcript},
                }})
                emit({"method": "turn/started", "params": {
                    "threadId": "voice-thread", "turn": {"id": f"turn-{index}"},
                }})
    if method == "turn/interrupt":
        interrupted.add(params["turnId"])
    if method == "thread/realtime/appendSpeech":
        spoken.append(params["text"])
        assert spoken == ["Hello back", "Again back"][:len(spoken)]
        if len(spoken) == 2:
            assert interrupted == {"turn-1", "turn-2"}
            Path(sys.argv[1]).write_text("spoken")
            emit({"method": "thread/realtime/closed", "params": {"threadId": "voice-thread"}})
    emit({"id": message["id"], "result": result})
"""


def fake_app_server(monkeypatch, tmp_path, mode):
    monkeypatch.delenv("OMNIGENT_VOICE_CONVERSATION", raising=False)
    monkeypatch.setenv("VOICE_TEST_SERVER_SECRET", "not-for-codex")
    monkeypatch.setattr(voice, "voice_availability", AsyncMock(return_value=(True, "")))
    original_spawn = asyncio.create_subprocess_exec
    processes = []
    proof = tmp_path / "spoken"

    async def spawn(*_args, **kwargs):
        assert "VOICE_TEST_SERVER_SECRET" not in kwargs["env"]
        assert "OPENAI_API_KEY" not in kwargs["env"]
        assert not list(Path(kwargs["cwd"]).iterdir())
        process = await original_spawn(
            sys.executable, "-u", "-c", FAKE_SERVER, str(proof), mode, **kwargs
        )
        processes.append(process)
        return process

    monkeypatch.setattr(voice, "create_subprocess_exec", spawn)
    return processes, proof


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["relay", "stop", "idle"])
async def test_voice_relay_over_stdio(monkeypatch, tmp_path, mode):
    processes, proof = fake_app_server(monkeypatch, tmp_path, mode)
    if mode == "idle":
        monkeypatch.setattr(voice, "_IDLE_SECONDS", 0.5)
    store = Mock()
    conversation = SimpleNamespace(
        id="session", title="Example", live_status="running" if mode == "relay" else "idle"
    )
    store.get_conversation.return_value = conversation
    replies = {
        text: ConversationItem(
            id=f"reply-{text}",
            type="message",
            status="completed",
            response_id=f"response-{text}",
            created_at=0,
            data=MessageData(
                role="assistant",
                agent="example",
                content=[{"type": "output_text", "text": f"{text} back"}],
            ),
        )
        for text in ("Hello", "Again")
    }
    store.list_items.side_effect = lambda *args, **kwargs: PagedList(
        data=[replies[kwargs["after"]]] if kwargs.get("after") in replies else []
    )
    app = FastAPI()
    app.state.post_server_message = AsyncMock(
        side_effect=lambda _session, _user, text: {"item_id": text}
    )
    app.include_router(voice.create_voice_router(store, None, None))
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://example.test"
        ) as client:
            response = await client.post("/sessions/session/voice", json={"sdp": "offer"})
            assert response.status_code == 200, response.text
            assert response.json()["sdp"] == "answer"
            if mode == "relay":
                app.state.post_server_message.assert_not_awaited()
                conversation.live_status = "idle"
            if mode == "stop":
                duplicate = await client.post("/sessions/session/voice", json={"sdp": "offer"})
                assert duplicate.status_code == 409
                voice_id = response.json()["voice_id"]
                stopped = await client.delete(f"/sessions/session/voice/{voice_id}")
                assert stopped.status_code == 204
            await asyncio.wait_for(processes[0].wait(), timeout=5)
            assert processes[0].returncode is not None
            if mode == "relay":
                assert app.state.post_server_message.await_args_list == [
                    call("session", None, "Hello"),
                    call("session", None, "Again"),
                ]
                assert proof.read_text() == "spoken"
            else:
                app.state.post_server_message.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("disabled_value", ["0", "false", "FALSE", "off", "Off", "no", " 0 "])
async def test_voice_flag_off(monkeypatch, disabled_value):
    monkeypatch.setenv("OMNIGENT_VOICE_CONVERSATION", disabled_value)
    app = FastAPI()
    app.include_router(voice.create_voice_router(Mock(), None, None))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://example.test"
    ) as client:
        response = await client.post("/sessions/session/voice", json={"sdp": "offer"})
        assert response.status_code == 404
    assert await voice.voice_availability() == (False, "Voice conversation is disabled.")


@pytest.mark.asyncio
@pytest.mark.parametrize("env_value", [None, "", "1", "true", "on"])
async def test_voice_flag_default_on(monkeypatch, env_value):
    if env_value is None:
        monkeypatch.delenv("OMNIGENT_VOICE_CONVERSATION", raising=False)
    else:
        monkeypatch.setenv("OMNIGENT_VOICE_CONVERSATION", env_value)
    monkeypatch.setattr(voice, "_availability_cache", None)
    monkeypatch.setattr(voice, "_probe_voice_availability", AsyncMock(return_value=(True, "")))
    assert await voice.voice_availability() == (True, "")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("version", "account", "available"),
    [
        ((0, 169, 9), {"kind": "chatgpt"}, False),
        ((0, 170, 0), {"kind": "api_key"}, False),
        ((0, 170, 0), {"kind": "chatgpt"}, True),
    ],
)
async def test_voice_availability_requires_recent_codex_and_chatgpt(
    monkeypatch, version, account, available
):
    monkeypatch.delenv("OMNIGENT_VOICE_CONVERSATION", raising=False)
    monkeypatch.setattr(voice, "_availability_cache", None)
    monkeypatch.setattr(voice, "find_codex", lambda _name: "codex")
    monkeypatch.setattr(voice, "_codex_cli_version", AsyncMock(return_value=version))
    monkeypatch.setattr(voice, "probe_harness_account", lambda _name, **_kwargs: account)
    actual, reason = await voice.voice_availability()
    assert actual is available
    assert bool(reason) is not available


@pytest.mark.asyncio
async def test_voice_handoff_is_persisted_by_the_composer_message_path(
    client, monkeypatch, tmp_path
):
    """Real session store and dispatch route, with only Codex and the runner mocked."""
    processes, proof = fake_app_server(monkeypatch, tmp_path, "relay")
    forwarded = []

    def accept(request):
        payload = json.loads(request.content)
        if payload.get("type") == "message":
            forwarded.append(payload)
        return httpx.Response(202, json={"queued": True})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(accept), base_url="http://runner"
    ) as runner:

        async def runner_client(*_args, **_kwargs):
            return runner

        monkeypatch.setattr("omnigent.server.routes.sessions._get_runner_client", runner_client)
        agent = await create_test_agent(client)
        session_id = agent["_session_id"]
        path = f"/v1/sessions/{session_id}"
        response = await client.post(f"{path}/voice", json={"sdp": "offer"})
        assert response.status_code == 200, response.text
        voice_id = response.json()["voice_id"]
        try:
            for index, text in enumerate(("Hello", "Again"), 1):
                await poll_until_async(lambda index=index: len(forwarded) >= index, timeout_s=10)
                assert forwarded[index - 1]["persisted_item_id"]
                reply = await client.post(
                    f"{path}/events",
                    json={
                        "type": "external_assistant_message",
                        "data": {
                            "agent": "example",
                            "text": f"{text} back",
                            "response_id": f"response-{index}",
                        },
                    },
                )
                assert reply.status_code == 202, reply.text
                idle = await client.post(
                    f"{path}/events",
                    json={"type": "external_session_status", "data": {"status": "idle"}},
                )
                assert idle.status_code == 202, idle.text
            await poll_until_async(proof.exists, timeout_s=10)
            items = (await client.get(f"{path}/items")).json()["data"]
            texts = {
                (item["role"], block["text"])
                for item in items
                if item["type"] == "message"
                for block in item["content"]
                if "text" in block
            }
            assert {
                ("user", "Hello"),
                ("assistant", "Hello back"),
                ("user", "Again"),
                ("assistant", "Again back"),
            } <= texts
        finally:
            await client.delete(f"{path}/voice/{voice_id}")
            await asyncio.wait_for(processes[0].wait(), timeout=5)


def test_speakable_reply_omits_code_and_bounds_length():
    assert voice.speakable_reply("Short answer.") == "Short answer."
    assert voice.speakable_reply("Result:\n```py\nprint(1)\n```") == (
        "Result: The full answer is in the chat."
    )
    spoken = voice.speakable_reply("word " * 200)
    assert len(spoken) <= 600 + len(" The full answer is in the chat.")
    assert spoken.endswith("The full answer is in the chat.")


@pytest.mark.asyncio
async def test_voice_availability_coalesces_concurrent_probes(monkeypatch):
    monkeypatch.delenv("OMNIGENT_VOICE_CONVERSATION", raising=False)
    monkeypatch.setattr(voice, "_availability_cache", None)
    monkeypatch.setattr(voice, "_availability_lock", asyncio.Lock())

    async def probe():
        await asyncio.sleep(0.01)
        return True, ""

    mocked = AsyncMock(side_effect=probe)
    monkeypatch.setattr(voice, "_probe_voice_availability", mocked)
    assert (
        await asyncio.gather(*(voice.voice_availability() for _ in range(5))) == [(True, "")] * 5
    )
    mocked.assert_awaited_once()


@pytest.mark.asyncio
async def test_failed_voice_reply_unblocks_next_handoff(monkeypatch):
    store = Mock()
    conv = SimpleNamespace(id="session", live_status="failed")
    store.get_conversation.return_value = conv
    store.list_items.return_value = PagedList(data=[])
    posted = AsyncMock(return_value={"item_id": "user"})
    voice_call = voice.VoiceCall("session", None, store, posted)
    speak = AsyncMock()
    monkeypatch.setattr(voice_call, "speak", speak)
    voice_call.queue.put_nowait("first")
    voice_call.queue.put_nowait("second")
    task = asyncio.create_task(voice_call.relay())
    try:
        await poll_until_async(lambda: speak.await_count == 2, timeout_s=5)
        assert posted.await_args_list == [
            call("session", None, "first"),
            call("session", None, "second"),
        ]
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


class _HeaderTestAuth(AuthProvider):
    """Minimal multi-user header auth for voice availability and host-selection tests."""

    def get_user_id(self, request):
        return request.headers.get("X-Test-User")


def _register_host(
    registry: HostRegistry,
    *,
    host_id: str,
    owner: str | None,
    voice_available: bool | None = True,
    capabilities: list[str] | None = None,
) -> HostConnection:
    hello = HostHelloFrame(
        version="0.24.0",
        frame_protocol_version=1,
        name=f"host-{host_id[:6]}",
        capabilities=[CAP_VOICE_CONVERSATION] if capabilities is None else capabilities,
        voice_available=voice_available,
    )
    return registry.register(host_id, Mock(), hello, owner=owner)


def _start_host_voice_bridge(
    conn: HostConnection,
    manager: host_voice.HostVoiceManager,
) -> asyncio.Task[None]:
    """Pump server outbound host frames into a real HostVoiceManager and deliver replies back."""

    async def on_event(event: HostVoiceEventFrame) -> None:
        deliver_voice_event(conn, event)

    async def _dispatch(frame: object) -> None:
        if isinstance(frame, HostVoiceStartFrame):
            result = await manager.handle_start(frame, on_event)
            future = conn.pending_voice_starts.pop(frame.request_id, None)
            if future is not None and not future.done():
                future.set_result(result)
        elif isinstance(frame, HostVoiceSpeakFrame):
            result_speak = await manager.handle_speak(frame)
            future_speak = conn.pending_voice_speaks.pop(frame.request_id, None)
            if future_speak is not None and not future_speak.done():
                future_speak.set_result(result_speak)
        elif isinstance(frame, HostVoiceStopFrame):
            result_stop = await manager.handle_stop(frame)
            future_stop = conn.pending_voice_stops.pop(frame.request_id, None)
            if future_stop is not None and not future_stop.done():
                future_stop.set_result(result_stop)

    async def pump() -> None:
        tasks: set[asyncio.Task[None]] = set()
        try:
            while True:
                outbound = await conn.outbound_queue.get()
                if outbound is None:
                    return
                frame = decode_host_frame(outbound.data)
                task = asyncio.create_task(_dispatch(frame))
                tasks.add(task)
                task.add_done_callback(tasks.discard)
        finally:
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)

    return asyncio.create_task(pump())


@pytest.mark.asyncio
async def test_info_voice_availability_is_scoped_per_user(
    monkeypatch, db_uri, tmp_path, runtime_init
) -> None:
    """User A's online voice host enables /v1/info for User A only, never User B or anonymous."""
    _ = runtime_init
    from omnigent.runtime.agent_cache import AgentCache
    from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
    from omnigent.stores.artifact_store.local import LocalArtifactStore
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
    from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore

    monkeypatch.delenv("OMNIGENT_VOICE_CONVERSATION", raising=False)
    monkeypatch.setattr(voice, "_availability_cache", None)
    monkeypatch.setattr(
        voice,
        "_probe_voice_availability",
        AsyncMock(return_value=(False, "Voice conversation requires Codex 0.170.0 or newer.")),
    )

    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    app = create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        auth_provider=_HeaderTestAuth(),
    )
    registry: HostRegistry = app.state.host_registry
    alice_host = _register_host(
        registry,
        host_id="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        owner="alice@example.com",
        voice_available=True,
    )

    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://example.test"
        ) as client:
            alice_info = (
                await client.get("/v1/info", headers={"X-Test-User": "alice@example.com"})
            ).json()
            assert alice_info["voice_conversation_available"] is True
            assert alice_info["voice_conversation_reason"] == ""

            bob_info = (
                await client.get("/v1/info", headers={"X-Test-User": "bob@example.com"})
            ).json()
            assert bob_info["voice_conversation_available"] is False

            anon_info = (await client.get("/v1/info")).json()
            assert anon_info["voice_conversation_available"] is False

            # Explicit opt-out env disables voice even when the user's host advertises it.
            monkeypatch.setenv("OMNIGENT_VOICE_CONVERSATION", "0")
            disabled_info = (
                await client.get("/v1/info", headers={"X-Test-User": "alice@example.com"})
            ).json()
            assert disabled_info["voice_conversation_available"] is False
            monkeypatch.delenv("OMNIGENT_VOICE_CONVERSATION", raising=False)

            # Disconnecting Alice's host flips /v1/info back to unavailable.
            registry.deregister(alice_host.host_id, conn=alice_host)
            after_disconnect = (
                await client.get("/v1/info", headers={"X-Test-User": "alice@example.com"})
            ).json()
            assert after_disconnect["voice_conversation_available"] is False


@pytest.mark.asyncio
async def test_host_selection_prefers_session_host_and_enforces_owner_isolation(
    monkeypatch,
) -> None:
    """Prefer session's own host, fall back to caller's other host, never pick another user's."""
    monkeypatch.delenv("OMNIGENT_VOICE_CONVERSATION", raising=False)
    monkeypatch.setattr(voice, "_availability_cache", None)
    monkeypatch.setattr(
        voice,
        "_probe_voice_availability",
        AsyncMock(return_value=(False, "Voice conversation requires Codex 0.170.0 or newer.")),
    )

    registry = HostRegistry()
    auth = _HeaderTestAuth()
    alice_primary = _register_host(
        registry,
        host_id="11111111111111111111111111111111",
        owner="alice@example.com",
        voice_available=True,
    )
    alice_secondary = _register_host(
        registry,
        host_id="22222222222222222222222222222222",
        owner="alice@example.com",
        voice_available=True,
    )
    bob_host = _register_host(
        registry,
        host_id="33333333333333333333333333333333",
        owner="bob@example.com",
        voice_available=True,
    )
    # Make alice_primary more recently active so alice_secondary wins only via session preference.
    alice_primary.last_frame_monotonic = 200.0
    alice_secondary.last_frame_monotonic = 100.0

    started_on: list[str] = []

    async def answer_on_host(conn: HostConnection) -> None:
        while True:
            outbound = await conn.outbound_queue.get()
            if outbound is None:
                return
            frame = decode_host_frame(outbound.data)
            if isinstance(frame, HostVoiceStartFrame):
                started_on.append(conn.host_id)
                fut = conn.pending_voice_starts.pop(frame.request_id, None)
                if fut is not None and not fut.done():
                    fut.set_result(
                        HostVoiceStartResultFrame(
                            request_id=frame.request_id,
                            voice_id=frame.voice_id,
                            status="ok",
                            sdp=f"answer-from-{conn.host_id}",
                        )
                    )
            elif isinstance(frame, HostVoiceStopFrame):
                fut_stop = conn.pending_voice_stops.pop(frame.request_id, None)
                if fut_stop is not None and not fut_stop.done():
                    fut_stop.set_result(
                        HostVoiceStopResultFrame(
                            request_id=frame.request_id,
                            voice_id=frame.voice_id,
                            status="ok",
                        )
                    )

    pumps = [
        asyncio.create_task(answer_on_host(c)) for c in (alice_primary, alice_secondary, bob_host)
    ]
    store = Mock()
    conv = SimpleNamespace(
        id="session-1",
        title="Shared",
        live_status="idle",
        host_id=alice_secondary.host_id,
        user_id="alice@example.com",
    )
    store.get_conversation.return_value = conv
    store.list_items.return_value = PagedList(data=[])
    permission_store = Mock()
    permission_store.is_admin.return_value = False
    permission_store.get.return_value = "edit"

    app = FastAPI()
    app.state.post_server_message = AsyncMock(return_value={"item_id": "m1"})
    app.include_router(
        voice.create_voice_router(store, permission_store, auth, host_registry=registry)
    )

    try:
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://example.test"
            ) as client:
                # 1. Session's own host (alice_secondary) is preferred over alice_primary.
                resp = await client.post(
                    "/sessions/session-1/voice",
                    json={"sdp": "offer"},
                    headers={"X-Test-User": "alice@example.com"},
                )
                assert resp.status_code == 200, resp.text
                assert resp.json()["sdp"] == f"answer-from-{alice_secondary.host_id}"
                await client.delete(
                    f"/sessions/session-1/voice/{resp.json()['voice_id']}",
                    headers={"X-Test-User": "alice@example.com"},
                )

                # 2. When session's host is on Bob's machine, Alice uses her own host, never Bob's.
                conv.host_id = bob_host.host_id
                resp2 = await client.post(
                    "/sessions/session-1/voice",
                    json={"sdp": "offer"},
                    headers={"X-Test-User": "alice@example.com"},
                )
                assert resp2.status_code == 200, resp2.text
                assert started_on[-1] in {alice_primary.host_id, alice_secondary.host_id}
                assert bob_host.host_id not in started_on
                await client.delete(
                    f"/sessions/session-1/voice/{resp2.json()['voice_id']}",
                    headers={"X-Test-User": "alice@example.com"},
                )

                # 3. Carol has edit permission on Bob's session but owns no voice host -> 503.
                resp3 = await client.post(
                    "/sessions/session-1/voice",
                    json={"sdp": "offer"},
                    headers={"X-Test-User": "carol@example.com"},
                )
                assert resp3.status_code == 503
                assert bob_host.host_id not in started_on
    finally:
        for conn in (alice_primary, alice_secondary, bob_host):
            conn.outbound_queue.put_nowait(None)
        await asyncio.gather(*pumps, return_exceptions=True)


@pytest.mark.asyncio
async def test_host_delegated_voice_end_to_end_relay_stop_and_disconnect(
    monkeypatch, tmp_path
) -> None:
    """Full proxied SDP -> handoff -> reply appendSpeech -> teardown and disconnect cleanup."""
    monkeypatch.delenv("OMNIGENT_VOICE_CONVERSATION", raising=False)
    monkeypatch.setenv("VOICE_TEST_SERVER_SECRET", "not-for-codex")
    monkeypatch.setattr(voice, "_availability_cache", None)
    monkeypatch.setattr(
        voice,
        "_probe_voice_availability",
        AsyncMock(return_value=(False, "Voice conversation requires Codex 0.170.0 or newer.")),
    )

    original_spawn = asyncio.create_subprocess_exec
    processes: list[asyncio.subprocess.Process] = []
    proof = tmp_path / "spoken"
    mode_ref = ["relay"]

    async def spawn(*_args, **kwargs):
        assert "VOICE_TEST_SERVER_SECRET" not in kwargs["env"]
        assert "OPENAI_API_KEY" not in kwargs["env"]
        assert not list(Path(kwargs["cwd"]).iterdir())
        process = await original_spawn(
            sys.executable, "-u", "-c", FAKE_SERVER, str(proof), mode_ref[0], **kwargs
        )
        processes.append(process)
        return process

    monkeypatch.setattr(host_voice, "create_subprocess_exec", spawn)

    registry = HostRegistry()
    auth = _HeaderTestAuth()
    host_conn = _register_host(
        registry,
        host_id="44444444444444444444444444444444",
        owner="alice@example.com",
        voice_available=True,
    )
    manager = host_voice.HostVoiceManager()
    bridge = _start_host_voice_bridge(host_conn, manager)

    store = Mock()
    conv = SimpleNamespace(
        id="session-host",
        title="Host Voice",
        live_status="idle",
        host_id=host_conn.host_id,
        user_id="alice@example.com",
    )
    store.get_conversation.return_value = conv
    replies = {
        text: ConversationItem(
            id=f"reply-{text}",
            type="message",
            status="completed",
            response_id=f"response-{text}",
            created_at=0,
            data=MessageData(
                role="assistant",
                agent="example",
                content=[{"type": "output_text", "text": f"{text} back"}],
            ),
        )
        for text in ("Hello", "Again")
    }
    store.list_items.side_effect = lambda *args, **kwargs: PagedList(
        data=[replies[kwargs["after"]]] if kwargs.get("after") in replies else []
    )

    app = FastAPI()
    app.state.post_server_message = AsyncMock(
        side_effect=lambda _session, _user, text: {"item_id": text}
    )
    app.include_router(voice.create_voice_router(store, None, auth, host_registry=registry))

    try:
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://example.test"
            ) as client:
                # 1. Relay mode: handoffs + interrupts + appendSpeech + clean close.
                response = await client.post(
                    "/sessions/session-host/voice",
                    json={"sdp": "offer"},
                    headers={"X-Test-User": "alice@example.com"},
                )
                assert response.status_code == 200, response.text
                assert response.json()["sdp"] == "answer"
                await asyncio.wait_for(processes[0].wait(), timeout=5)
                assert app.state.post_server_message.await_args_list == [
                    call("session-host", "alice@example.com", "Hello"),
                    call("session-host", "alice@example.com", "Again"),
                ]
                assert proof.read_text() == "spoken"

                # 2. Stop mode: duplicate start returns 409; DELETE tears down cleanly.
                mode_ref[0] = "stop"
                # Wait briefly for the previous call's done callback to release the slot.
                await poll_until_async(lambda: not host_conn.voice_events, timeout_s=5)
                resp_stop = await client.post(
                    "/sessions/session-host/voice",
                    json={"sdp": "offer"},
                    headers={"X-Test-User": "alice@example.com"},
                )
                assert resp_stop.status_code == 200, resp_stop.text
                dup = await client.post(
                    "/sessions/session-host/voice",
                    json={"sdp": "offer"},
                    headers={"X-Test-User": "alice@example.com"},
                )
                assert dup.status_code == 409
                deleted = await client.delete(
                    f"/sessions/session-host/voice/{resp_stop.json()['voice_id']}",
                    headers={"X-Test-User": "alice@example.com"},
                )
                assert deleted.status_code == 204
                await asyncio.wait_for(processes[1].wait(), timeout=5)

                # 3. Host disconnect mid-call frees the session slot immediately (no stale 409).
                resp_disc = await client.post(
                    "/sessions/session-host/voice",
                    json={"sdp": "offer"},
                    headers={"X-Test-User": "alice@example.com"},
                )
                assert resp_disc.status_code == 200, resp_disc.text
                # Sever the bridge before deregistering so no host-emitted closed frame can arrive;
                # only HostRegistry._fail_pending_voice_rpcs can unblock and free the slot.
                host_conn.outbound_queue.put_nowait(None)
                await asyncio.gather(bridge, return_exceptions=True)
                registry.deregister(host_conn.host_id, conn=host_conn)
                await poll_until_async(lambda: not host_conn.voice_events, timeout_s=5)
                await manager.close_all()
                await asyncio.wait_for(processes[2].wait(), timeout=5)
                # Re-registering the host and starting again succeeds (not stuck in 409).
                reconnected = _register_host(
                    registry,
                    host_id=host_conn.host_id,
                    owner="alice@example.com",
                    voice_available=True,
                )
                reconnected_bridge = _start_host_voice_bridge(reconnected, manager)
                try:
                    resp_after = await client.post(
                        "/sessions/session-host/voice",
                        json={"sdp": "offer"},
                        headers={"X-Test-User": "alice@example.com"},
                    )
                    assert resp_after.status_code == 200, resp_after.text
                    await client.delete(
                        f"/sessions/session-host/voice/{resp_after.json()['voice_id']}",
                        headers={"X-Test-User": "alice@example.com"},
                    )
                    await asyncio.wait_for(processes[3].wait(), timeout=5)
                finally:
                    reconnected.outbound_queue.put_nowait(None)
                    await asyncio.gather(reconnected_bridge, return_exceptions=True)
    finally:
        host_conn.outbound_queue.put_nowait(None)
        await manager.close_all()
        await asyncio.gather(bridge, return_exceptions=True)


@pytest.mark.asyncio
async def test_host_unavailable_falls_through_to_second_host_and_filters_host_commands(
    monkeypatch,
) -> None:
    """An unavailable preferred host falls through to the user's next online voice host."""
    monkeypatch.delenv("OMNIGENT_VOICE_CONVERSATION", raising=False)
    monkeypatch.setattr(voice, "_availability_cache", None)
    monkeypatch.setattr(
        voice,
        "_probe_voice_availability",
        AsyncMock(return_value=(False, "Voice conversation requires Codex 0.170.0 or newer.")),
    )

    registry = HostRegistry()
    auth = _HeaderTestAuth()
    first = _register_host(
        registry,
        host_id="55555555555555555555555555555555",
        owner="alice@example.com",
        voice_available=True,
    )
    second = _register_host(
        registry,
        host_id="66666666666666666666666666666666",
        owner="alice@example.com",
        voice_available=True,
    )

    async def pump_first() -> None:
        while True:
            outbound = await first.outbound_queue.get()
            if outbound is None:
                return
            frame = decode_host_frame(outbound.data)
            if isinstance(frame, HostVoiceStartFrame):
                fut = first.pending_voice_starts.pop(frame.request_id, None)
                if fut is not None and not fut.done():
                    fut.set_result(
                        HostVoiceStartResultFrame(
                            request_id=frame.request_id,
                            voice_id=frame.voice_id,
                            status="failed",
                            error="Voice conversation requires a Codex ChatGPT login.",
                            error_code="unavailable",
                        )
                    )

    async def pump_second() -> None:
        while True:
            outbound = await second.outbound_queue.get()
            if outbound is None:
                return
            frame = decode_host_frame(outbound.data)
            if isinstance(frame, HostVoiceStartFrame):
                fut = second.pending_voice_starts.pop(frame.request_id, None)
                if fut is not None and not fut.done():
                    fut.set_result(
                        HostVoiceStartResultFrame(
                            request_id=frame.request_id,
                            voice_id=frame.voice_id,
                            status="ok",
                            sdp="answer-from-second",
                        )
                    )
            elif isinstance(frame, HostVoiceStopFrame):
                fut_stop = second.pending_voice_stops.pop(frame.request_id, None)
                if fut_stop is not None and not fut_stop.done():
                    fut_stop.set_result(
                        HostVoiceStopResultFrame(
                            request_id=frame.request_id,
                            voice_id=frame.voice_id,
                            status="ok",
                        )
                    )

    pumps = [asyncio.create_task(pump_first()), asyncio.create_task(pump_second())]
    store = Mock()
    conv = SimpleNamespace(
        id="session-fallthrough",
        title="Fallthrough",
        live_status="idle",
        host_id=first.host_id,
        user_id="alice@example.com",
    )
    store.get_conversation.return_value = conv
    store.list_items.return_value = PagedList(data=[])
    app = FastAPI()
    app.state.post_server_message = AsyncMock(return_value={"item_id": "m1"})
    app.include_router(voice.create_voice_router(store, None, auth, host_registry=registry))

    try:
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://example.test"
            ) as client:
                resp = await client.post(
                    "/sessions/session-fallthrough/voice",
                    json={"sdp": "offer"},
                    headers={"X-Test-User": "alice@example.com"},
                )
                assert resp.status_code == 200, resp.text
                assert resp.json()["sdp"] == "answer-from-second"
                voice_id = resp.json()["voice_id"]

                # A shell-command handoff (`!ls`) is blocked on the server.
                deliver_voice_event(
                    second,
                    HostVoiceEventFrame(voice_id=voice_id, event="handoff", transcript="!ls"),
                )
                await asyncio.sleep(0.05)
                app.state.post_server_message.assert_not_awaited()

                await client.delete(
                    f"/sessions/session-fallthrough/voice/{voice_id}",
                    headers={"X-Test-User": "alice@example.com"},
                )
    finally:
        first.outbound_queue.put_nowait(None)
        second.outbound_queue.put_nowait(None)
        await asyncio.gather(*pumps, return_exceptions=True)


@pytest.mark.asyncio
async def test_host_unavailable_falls_back_to_server_local_voice(monkeypatch, tmp_path) -> None:
    """When every caller host returns unavailable, the route falls back to a server-local call."""
    monkeypatch.delenv("OMNIGENT_VOICE_CONVERSATION", raising=False)
    monkeypatch.setattr(voice, "_availability_cache", None)
    monkeypatch.setattr(voice, "_probe_voice_availability", AsyncMock(return_value=(True, "")))

    original_spawn = asyncio.create_subprocess_exec
    local_processes: list[asyncio.subprocess.Process] = []
    proof = tmp_path / "local-spoken"

    async def local_spawn(*_args, **kwargs):
        process = await original_spawn(
            sys.executable, "-u", "-c", FAKE_SERVER, str(proof), "stop", **kwargs
        )
        local_processes.append(process)
        return process

    monkeypatch.setattr(voice, "create_subprocess_exec", local_spawn)

    registry = HostRegistry()
    auth = _HeaderTestAuth()
    only_host = _register_host(
        registry,
        host_id="77777777777777777777777777777777",
        owner="alice@example.com",
        voice_available=True,
    )

    async def pump_unavailable() -> None:
        while True:
            outbound = await only_host.outbound_queue.get()
            if outbound is None:
                return
            frame = decode_host_frame(outbound.data)
            if isinstance(frame, HostVoiceStartFrame):
                fut = only_host.pending_voice_starts.pop(frame.request_id, None)
                if fut is not None and not fut.done():
                    fut.set_result(
                        HostVoiceStartResultFrame(
                            request_id=frame.request_id,
                            voice_id=frame.voice_id,
                            status="failed",
                            error="Voice conversation requires a Codex ChatGPT login.",
                            error_code="unavailable",
                        )
                    )

    pump = asyncio.create_task(pump_unavailable())
    store = Mock()
    conv = SimpleNamespace(
        id="session-local-fallback",
        title="Fallback",
        live_status="idle",
        host_id=only_host.host_id,
        user_id="alice@example.com",
    )
    store.get_conversation.return_value = conv
    store.list_items.return_value = PagedList(data=[])
    app = FastAPI()
    app.state.post_server_message = AsyncMock(return_value={"item_id": "m1"})
    app.include_router(voice.create_voice_router(store, None, auth, host_registry=registry))

    try:
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://example.test"
            ) as client:
                resp = await client.post(
                    "/sessions/session-local-fallback/voice",
                    json={"sdp": "offer"},
                    headers={"X-Test-User": "alice@example.com"},
                )
                assert resp.status_code == 200, resp.text
                assert resp.json()["sdp"] == "answer"
                assert len(local_processes) == 1
                deleted = await client.delete(
                    f"/sessions/session-local-fallback/voice/{resp.json()['voice_id']}",
                    headers={"X-Test-User": "alice@example.com"},
                )
                assert deleted.status_code == 204
                await asyncio.wait_for(local_processes[0].wait(), timeout=5)
    finally:
        only_host.outbound_queue.put_nowait(None)
        await asyncio.gather(pump, return_exceptions=True)
