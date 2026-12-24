"""A new cloud session gets the caller's prompt as its own first prompt, MCP servers or not.

A prompt sent later reaches the cloud session as another session's message, which it may refuse.
"""

import importlib.util
import sys
import threading
import urllib.error
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "claude_cloud_acp", Path(__file__).with_name("claude_cloud_acp.py")
)
bridge = importlib.util.module_from_spec(_spec)
sys.modules["claude_cloud_acp"] = bridge
_spec.loader.exec_module(bridge)

BRIEF = "run the command"
RESULT = {"type": "result"}
SETUP_FAILED = {"type": "result", "is_error": True, "errors": ["Setup script failed."]}


@pytest.fixture
def calls(monkeypatch, tmp_path):
    """Fake cloud that records, in order, what the bridge does to it."""
    made: list[tuple] = []

    def create(text, *_args, servers=()):
        made.append(("create", text, *servers))
        return "session_00000000000"

    monkeypatch.setattr(bridge, "STATE_FILE", tmp_path / "state" / "sessions.json")
    monkeypatch.setattr(bridge, "create_cloud_session", create)
    monkeypatch.setattr(
        bridge, "register_mcp", lambda _id, servers: made.append(("mcp", *servers)) or (1, False)
    )
    monkeypatch.setattr(
        bridge, "send_message", lambda _id, text: made.append(("send", text)) or (2, False)
    )
    monkeypatch.setattr(bridge, "send", lambda _message: None)
    monkeypatch.setattr(bridge, "STALL_TIMEOUT_S", 0.3)  # a turn that waits fails at once
    bridge.SESSIONS.clear()
    return made


def start(*events: dict, mcp: bool = True) -> bridge.Session:
    """An ACP session whose cloud stream yields *events*."""
    session = bridge.SESSIONS["acp-a"] = bridge.Session("/repo", "acp-a")
    session.reader = threading.current_thread()  # no network stream
    session.mcp = {"omnigent": object()} if mcp else {}
    for number, payload in enumerate(events, 1):
        session.events.put({"sequence_num": str(number), "payload": payload})
    return session


def test_mcp_session_gets_servers_and_brief_at_creation_and_posts_nothing_after(
    calls, monkeypatch
):
    for name in ("post_active", "post_event"):
        monkeypatch.setattr(bridge, name, lambda *_: pytest.fail("posted after the create"))
    start(RESULT)
    assert bridge.run_turn("acp-a", BRIEF) == "end_turn"
    assert calls == [("create", BRIEF, "omnigent")]


def test_session_without_mcp_registers_nothing(calls):
    start(RESULT, mcp=False)
    assert bridge.run_turn("acp-a", BRIEF) == "end_turn"
    assert calls == [("create", BRIEF)]


def test_next_message_registers_mcp_before_it_is_sent(calls, monkeypatch):
    monkeypatch.setattr(bridge, "check_model", lambda *_: None)
    monkeypatch.setattr(bridge, "check_effort", lambda *_: None)
    session = start(RESULT)
    bridge.run_turn("acp-a", BRIEF)
    session.events.put({"sequence_num": "3", "payload": RESULT})
    assert bridge.run_turn("acp-a", "and then") == "end_turn"
    assert calls[1:] == [("mcp", "omnigent"), ("send", "and then")]


def events_of(body: dict, legacy: bool) -> list[dict]:
    """Each event's content, checking its wrapping on the way."""
    key = "data" if legacy else "payload"
    keys = {"type", "data"} if legacy else {"payload"}
    assert all(set(event) == keys for event in body["events"]), body["events"]
    return [event[key] for event in body["events"]]


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("servers", [("omnigent", "echo"), ()])
def test_creation_events_set_mcp_servers_ahead_of_the_prompt(monkeypatch, legacy, servers):
    bodies: list[tuple[str, dict]] = []

    def api(path, body=None, _method=None):
        bodies.append((path, body))
        if legacy and path == "/v1/code/sessions":
            raise urllib.error.HTTPError(path, 404, "Not Found", {}, None)
        return {"id": "session_00000000000"}

    monkeypatch.setattr(bridge, "call_api", api)
    source = {"remote_url": "https://github.com/o/r", "environment_id": "env_x"}
    bridge.create_cloud_session(BRIEF, "/repo", source=source, servers=servers)
    path, body = bodies[-1]
    assert path == ("/v1/sessions" if legacy else "/v1/code/sessions")
    events = events_of(body, legacy)
    wanted = {name: {"type": "sdk", "name": name} for name in servers}
    requests = [event.get("request", {}) for event in events]
    subtypes = [request.get("subtype") for request in requests]
    expected = ["apply_flag_settings", *(["mcp_set_servers"] if servers else []), None]
    assert subtypes == expected
    assert events[-1]["type"] == "user" and events[-1]["message"]["content"] == BRIEF
    if servers:
        assert events[-2]["type"] == "control_request" and events[-2]["request_id"]
        assert requests[-2]["servers"] == wanted


@pytest.mark.usefixtures("calls")
def test_failed_setup_script_fails_the_turn_and_forgets_the_dead_session():
    session = start(SETUP_FAILED)
    with pytest.raises(RuntimeError, match="setup failed: Setup script failed"):
        bridge.run_turn("acp-a", BRIEF)
    assert not bridge.recall()
    replaced = bridge.SESSIONS["acp-a"]
    assert replaced.cloud_id is None and replaced.mcp is session.mcp


@pytest.mark.usefixtures("calls")
def test_error_after_model_output_keeps_the_session():
    start({"type": "assistant", "message": {}}, SETUP_FAILED)
    assert bridge.run_turn("acp-a", BRIEF) == "end_turn"
    assert bridge.recall()["acp-a"] == "session_00000000000"


@pytest.mark.usefixtures("calls")
def test_error_on_a_later_message_keeps_the_session(monkeypatch):
    monkeypatch.setattr(bridge, "check_model", lambda *_: None)
    monkeypatch.setattr(bridge, "check_effort", lambda *_: None)
    session = start(RESULT)
    bridge.run_turn("acp-a", BRIEF)
    session.events.put({"sequence_num": "3", "payload": SETUP_FAILED})
    assert bridge.run_turn("acp-a", "and then") == "end_turn"
    assert bridge.SESSIONS["acp-a"] is session


@pytest.mark.usefixtures("calls")
def test_cancelled_first_turn_keeps_the_session(monkeypatch):
    session = start(SETUP_FAILED)

    def cancelled(*_args, **_kwargs):
        session.interrupted = True  # the interrupt ends the turn with an error result
        return "session_00000000000"

    monkeypatch.setattr(bridge, "create_cloud_session", cancelled)
    assert bridge.run_turn("acp-a", BRIEF) == "cancelled"
    assert bridge.SESSIONS["acp-a"] is session
