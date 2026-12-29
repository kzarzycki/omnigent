"""A cloud event with a field of an unexpected shape never fails the turn (#3909)."""

from __future__ import annotations

import importlib.util
import json
import sys
import threading
from pathlib import Path

import pytest

_PATH = Path(__file__).parents[2] / "integrations" / "claude-cloud-acp" / "claude_cloud_acp.py"
_spec = importlib.util.spec_from_file_location("claude_cloud_acp_malformed", _PATH)
assert _spec is not None and _spec.loader is not None
bridge = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = bridge
_spec.loader.exec_module(bridge)


def _tool_use(tool_input: object, name: str = "Agent") -> dict:
    block = {"type": "tool_use", "id": "call-1", "name": name, "input": tool_input}
    return {"type": "assistant", "message": {"content": [block]}}


MALFORMED: list[object] = [
    "a plain string",
    {"type": "env_manager_log", "data": "a plain string"},
    {"type": "control_response", "response": "a plain string"},
    {"type": "control_request", "request_id": "r", "request": "a plain string"},
    {"type": "assistant", "message": "a plain string"},
    {"type": "assistant", "message": {"content": "a plain string"}},
    {"type": "assistant", "message": {"content": ["a plain string", None, 7]}},
    {"type": "assistant", "message": {"usage": "a plain string", "content": []}},
    {"type": "assistant", "message": {"content": [{"type": "text", "text": {"not": "text"}}]}},
    {"type": "user", "message": {"content": ["a plain string"]}},
    {"type": "user", "message": "a plain string"},
    _tool_use("a plain string"),
    {"type": "result", "usage": "x", "modelUsage": {"claude-opus-5": "a plain string"}},
    {"type": "result", "is_error": True, "errors": "a plain string"},
]


@pytest.fixture(autouse=True)
def cloud(monkeypatch, tmp_path):
    monkeypatch.setattr(bridge, "STATE_FILE", tmp_path / "sessions.json")
    bridge.SESSIONS.clear()


@pytest.fixture
def sent(monkeypatch) -> list[dict]:
    messages: list[dict] = []
    monkeypatch.setattr(bridge, "send", messages.append)
    return messages


@pytest.fixture
def logged(monkeypatch) -> list[str]:
    lines: list[str] = []
    monkeypatch.setattr(bridge, "log", lines.append)
    return lines


@pytest.mark.parametrize("payload", MALFORMED)
def test_every_parser_reads_a_field_of_the_wrong_shape(payload):
    bridge.to_updates(payload, {})
    bridge.UsageTracker().note(bridge._obj(payload))
    bridge.Session("/repo").note_tools(bridge._obj(payload))


def test_a_string_log_and_string_blocks_are_shown():
    (log_line,), _ = bridge.to_updates({"type": "env_manager_log", "data": "cloning"})
    assert log_line["content"]["text"] == "[cloud] cloning\n"
    (said,), _ = bridge.to_updates({"type": "assistant", "message": {"content": ["hello"]}})
    assert said["content"]["text"] == "hello"


def test_a_string_tool_input_is_kept_under_a_key():
    (call,), _ = bridge.to_updates(_tool_use("ls -la"), {})
    assert call["rawInput"] == {"input": "ls -la"}


def _mirror(events: list[object]) -> str:
    session = bridge.SESSIONS["acp-a"] = bridge.Session("/repo", "acp-a")
    session.reader = threading.current_thread()
    for seq, payload in enumerate(events, 1):
        session.events.put({"sequence_num": str(seq), "payload": payload})
    return bridge._mirror("acp-a", session, 0)


def _texts(messages: list[dict]) -> list[str]:
    updates = [m["params"]["update"] for m in messages if m.get("method") == "session/update"]
    return [u["content"]["text"] for u in updates if u["sessionUpdate"] == "agent_message_chunk"]


def test_the_turn_completes_over_malformed_events(sent):
    said = {"type": "assistant", "message": {"content": [{"type": "text", "text": "done"}]}}
    events = [p for p in MALFORMED if not (isinstance(p, dict) and p["type"] == "result")]
    assert _mirror([*events, said, {"type": "result"}]) == "end_turn"
    assert _texts(sent)[-1] == "done"


def test_an_event_that_still_raises_is_skipped_and_named(sent, logged):
    # A call id that is an object cannot be tracked as open.
    bad = _tool_use({"prompt": "SECRET"})
    bad["message"]["content"][0]["id"] = {"not": "hashable"}
    said = {"type": "assistant", "message": {"content": [{"type": "text", "text": "done"}]}}
    assert _mirror([bad, said, {"type": "result"}]) == "end_turn"
    assert _texts(sent) == ["done"]
    warnings = [line for line in logged if "skipped" in line]
    assert warnings and "type='assistant'" in warnings[0] and "TypeError" in warnings[0]
    assert not any("SECRET" in line for line in logged)


def test_a_result_that_raises_still_ends_the_turn(monkeypatch, sent, logged):
    def broken(*_):
        raise ValueError("boom")

    monkeypatch.setattr(bridge, "to_updates", broken)
    assert _mirror([{"type": "result"}]) == "end_turn"


def test_replay_of_a_stored_log_skips_malformed_events(monkeypatch):
    history: list[object] = ["not an event", {"payload": {}}, {"sequence_num": "x"}]
    history += [{"sequence_num": str(n), "payload": p} for n, p in enumerate(MALFORMED, 1)]
    history.append(
        {
            "sequence_num": "90",
            "payload": {"type": "control_request", "request_id": {"not": "hashable"}},
        }
    )
    history.append(
        {
            "sequence_num": "91",
            "source": "client",
            "payload": {"type": "user", "message": {"content": "go on"}},
        }
    )
    monkeypatch.setattr(bridge, "call_api", lambda *_: {"data": history})
    session = bridge.Session("/repo")
    session.cloud_id = "session_01Malformed"

    behind = bridge.backlog(session, "go on", "go on")

    assert behind is not None and behind.messages[-1] == 91


def test_the_stream_skips_a_line_it_cannot_read(monkeypatch, logged):
    good = {"sequence_num": "3", "payload": {"type": "result"}}
    bad = [b"{broken", b'"sequence_num in a string"', b'{"sequence_num": "x"}']
    lines = [b"data: " + line for line in (*bad, json.dumps(good).encode())]

    class Response:
        def __enter__(self):
            return iter(lines)

        def __exit__(self, *_):
            return False

    monkeypatch.setattr(bridge, "_headers", dict)
    monkeypatch.setattr(bridge.urllib.request, "urlopen", lambda *_, **__: Response())
    stream = bridge.stream_events("session_01Malformed", 0)
    assert [next(stream) for _ in range(4)] == [None, None, None, good]


def test_a_tool_input_that_is_no_object_is_not_approved(monkeypatch):
    delivered: list[dict] = []
    monkeypatch.setattr(bridge, "deliver", lambda _s, _r, response: delivered.append(response))
    monkeypatch.setattr(bridge, "approve", lambda *_: pytest.fail("asked"))
    request = {"subtype": "can_use_tool", "tool_name": "Bash", "input": "rm -rf /"}
    bridge.answer_control(bridge.Session("/repo"), {"request_id": "r", "request": request})
    assert delivered[0]["behavior"] == "deny"


def test_a_failed_start_names_errors_of_any_shape(monkeypatch):
    for errors, expected in (("no setup", "no setup"), ([{"code": 7}], "'code': 7")):
        session = bridge.SESSIONS["acp-a"] = bridge.Session("/repo", "acp-a")
        with pytest.raises(RuntimeError, match=f"setup failed: .*{expected}"):
            bridge._drop_failed_start("acp-a", session, {"errors": errors})


@pytest.mark.parametrize(("data", "note"), [("cloning", "cloning"), ({"content": "ok"}, "ok")])
def test_the_live_stream_keeps_the_setup_note_and_survives_a_bad_event(data, note, logged):
    session = bridge.Session("/repo")
    block = {"type": "tool_use", "id": {"not": "hashable"}, "name": "Bash"}
    bad = {"type": "assistant", "message": {"content": [block]}}
    for payload in (bad, {"type": "env_manager_log", "data": data}, "a plain string"):
        session.events.put({"sequence_num": "1", "payload": payload})
    events = session.events_while_alive()
    for _ in range(3):
        next(events)
    assert session.setup_note == note
    assert any("skipped" in line for line in logged)


def test_usage_that_raises_does_not_end_the_turn(monkeypatch, sent, logged):
    def broken(*_):
        raise ValueError("boom")

    monkeypatch.setattr(bridge.UsageTracker, "note", broken)
    assert _mirror([{"type": "result"}]) == "end_turn"
    assert any("skipped" in line for line in logged)


def test_stored_text_is_found_past_a_malformed_message():
    said = {"type": "assistant", "message": {"content": [{"type": "text", "text": "done"}]}}
    events = [
        {"sequence_num": "1", "payload": {"type": "user", "message": "a plain string"}},
        {"sequence_num": "2", "payload": "a plain string"},
        {"sequence_num": "3", "payload": said},
    ]
    prompt = f"{bridge.REPLAY_HEAD}user: \n\nassistant: done{bridge.REPLAY_TAIL}next"
    assert bridge.stored_through(events, 1, prompt, "") == 3


def test_the_reader_keeps_reading_past_a_request_id_it_cannot_look_up(monkeypatch, logged):
    events = [
        {"sequence_num": "1", "payload": "a plain string"},
        {"sequence_num": "2", "payload": {"type": "control_request", "request_id": {}}},
        {"sequence_num": "3", "payload": {"type": "result"}},
    ]
    monkeypatch.setattr(bridge, "stream_events", lambda *_: iter(events))
    session = bridge.Session("/repo")
    session.follow(0)
    session.reader.join(timeout=10)
    assert [session.events.get_nowait() for _ in events] == events


def test_an_mcp_request_whose_message_is_no_object_reaches_the_server_empty(monkeypatch):
    delivered: list[dict] = []
    seen: list[object] = []

    class Proxy:
        def handle(self, message):
            seen.append(message)
            return {}

    monkeypatch.setattr(bridge, "deliver", lambda _s, _r, response: delivered.append(response))
    session = bridge.Session("/repo")
    session.mcp = {"omni": Proxy()}
    request = {"subtype": "mcp_message", "server_name": "omni", "message": "a plain string"}
    bridge.answer_control(session, {"request_id": "r", "request": request})
    assert seen == [{}] and delivered == [{"mcp_response": {}}]
