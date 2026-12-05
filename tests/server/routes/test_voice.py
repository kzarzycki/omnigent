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
