"""A start whose permission mode cannot be set says so in its reply; no other start does."""

import importlib.util
import sys
import threading
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "claude_cloud_acp", Path(__file__).with_name("claude_cloud_acp.py")
)
bridge = importlib.util.module_from_spec(_spec)
sys.modules["claude_cloud_acp"] = bridge
_spec.loader.exec_module(bridge)

CLOUD_ID = "session_00000000000"
MARKED = f"{bridge.MARKER}{CLOUD_ID}\n\n"
REFUSAL = (
    "Cannot set permission mode to bypassPermissions because the session was not launched "
    "with --dangerously-skip-permissions"
)
REFUSED = f"[cloud] permission mode bypassPermissions was not set: {REFUSAL}\n\n"
PLAN = "[cloud] permission mode plan was not set: the bridge does not send this mode\n\n"
RESULT = {"type": "result"}
OUTPUT = {"type": "assistant", "message": {}}


def reply(request_id: str, subtype: str = "error", error: str = REFUSAL) -> dict:
    """A control reply in the shape the Claude Agent SDK reads."""
    response = {"subtype": subtype, "request_id": request_id}
    if subtype == "error":
        response["error"] = error
    return {"type": "control_response", "response": response}


@pytest.fixture
def said(monkeypatch, tmp_path):
    """The agent message chunks the bridge sent Omnigent."""
    chunks: list[str] = []

    def send(message):
        update = message["params"]["update"]
        if update["sessionUpdate"] == "agent_message_chunk":
            chunks.append(update["content"]["text"])

    monkeypatch.setattr(bridge, "STATE_FILE", tmp_path / "sessions.json")
    monkeypatch.setattr(bridge, "send", send)
    monkeypatch.setattr(bridge, "send_message", lambda *_: (3, False))
    monkeypatch.setattr(bridge, "fetch_events", lambda *_: ([], None))
    monkeypatch.setattr(bridge, "check_model", lambda *_: None)
    monkeypatch.setattr(bridge, "check_effort", lambda *_: None)
    monkeypatch.setattr(bridge, "STALL_TIMEOUT_S", 0.3)
    monkeypatch.delenv("CLAUDE_CLOUD_PERMISSION_MODE", raising=False)
    bridge.SESSIONS.clear()
    return chunks


def queue_events(session: bridge.Session, *events: dict, first: int = 1) -> None:
    for number, payload in enumerate(events, first):
        session.events.put({"sequence_num": str(number), "payload": payload})


def start(monkeypatch, mode: str | None, answer=lambda _ids: [RESULT]) -> bridge.Session:
    """An ACP session asking for *mode*. *answer* takes the create body's control request
    ids by subtype and returns what the cloud stream then yields."""
    session = bridge.SESSIONS["acp-a"] = bridge.Session("/repo", "acp-a")
    session.reader = threading.current_thread()  # no network stream
    session.source = {"remote_url": "https://github.com/o/r", "environment_id": "env_x"}
    if mode:
        session.source["permission_mode"] = mode

    def api(_path, body=None, _method=None):
        ids = {
            event["payload"]["request"]["subtype"]: event["payload"]["request_id"]
            for event in body["events"]
            if event["payload"]["type"] == "control_request"
        }
        queue_events(session, *answer(ids), first=4)  # after the create body's events
        return {"id": CLOUD_ID}

    monkeypatch.setattr(bridge, "call_api", api)
    return session


def test_refused_mode_shows_one_line_with_the_clouds_error(said, monkeypatch):
    start(
        monkeypatch, "bypassPermissions", lambda ids: [reply(ids["set_permission_mode"]), RESULT]
    )
    assert bridge.run_turn("acp-a", "go") == "end_turn"
    assert said == [MARKED, REFUSED]


@pytest.mark.parametrize(
    ("error", "reason"), [("no\n  auto\n", "no auto"), ("", "no reason given")]
)
def test_refusal_is_one_line_whatever_the_error_holds(said, monkeypatch, error, reason):
    start(
        monkeypatch, "auto", lambda ids: [reply(ids["set_permission_mode"], error=error), RESULT]
    )
    bridge.run_turn("acp-a", "go")
    assert said == [MARKED, f"[cloud] permission mode auto was not set: {reason}\n\n"]


@pytest.mark.parametrize(
    ("answered", "subtype"),
    [("set_permission_mode", "success"), ("apply_flag_settings", "error")],
)
def test_other_replies_add_no_line(said, monkeypatch, answered, subtype):
    start(monkeypatch, "auto", lambda ids: [reply(ids[answered], subtype), RESULT])
    bridge.run_turn("acp-a", "go")
    assert said == [MARKED]


def test_unsent_mode_is_reported_at_creation(said, monkeypatch):
    start(monkeypatch, "plan")
    assert bridge.run_turn("acp-a", "go") == "end_turn"
    assert said == [MARKED, PLAN]


def test_unsent_mode_from_the_environment_is_reported(said, monkeypatch):
    monkeypatch.setenv("CLAUDE_CLOUD_PERMISSION_MODE", "plan")
    start(monkeypatch, None)
    bridge.run_turn("acp-a", "go")
    assert said == [MARKED, PLAN]


@pytest.mark.parametrize("mode", [None, "auto", "bypassPermissions"])
def test_no_mode_or_a_sent_mode_adds_no_line_at_creation(said, monkeypatch, mode):
    start(monkeypatch, mode)
    bridge.run_turn("acp-a", "go")
    assert said == [MARKED]


@pytest.mark.parametrize("mode", ["plan", "bypassPermissions"])
def test_next_turn_does_not_repeat_the_line(said, monkeypatch, mode):
    def answer(ids):
        refused = [reply(ids[s]) for s in ids if s == "set_permission_mode"]
        return [*refused, RESULT]

    session = start(monkeypatch, mode, answer)
    bridge.run_turn("acp-a", "go")
    said.clear()
    monkeypatch.setattr(bridge, "send_message", lambda *_: (6, False))
    queue_events(session, RESULT, first=7)
    bridge.run_turn("acp-a", "and then")
    assert said == []


@pytest.mark.parametrize("mode", ["plan", "bypassPermissions"])
def test_retry_of_a_failed_first_turn_shows_the_line_once(said, monkeypatch, mode):
    def answer(ids):
        refused = [reply(ids[s]) for s in ids if s == "set_permission_mode"]
        return [*refused, OUTPUT]  # output, then silence: the turn stalls

    session = start(monkeypatch, mode, answer)
    # A retry reads the log first: the prompt is there, with no result yet.
    prompt = {"type": "user", "message": {"content": "go"}}
    log = [{"sequence_num": "3", "source": "client", "payload": prompt}]
    with pytest.raises(RuntimeError, match="made no progress"):
        bridge.run_turn("acp-a", "go")
    said.clear()  # Omnigent drops what a failed turn showed
    monkeypatch.setattr(bridge, "fetch_events", lambda *_: (log, None))
    queue_events(session, RESULT, first=6)
    bridge.run_turn("acp-a", "go")
    assert said == [MARKED, PLAN if mode == "plan" else REFUSED]


def test_reattach_after_a_seen_turn_shows_no_line(said, monkeypatch):
    log = [
        {"sequence_num": "1", "source": "client", "payload": {"type": "user", "message": {}}},
        {"sequence_num": "2", "payload": reply("set_permission_mode-x-bypassPermissions")},
        {"sequence_num": "3", "payload": RESULT},
    ]
    monkeypatch.setattr(bridge, "fetch_events", lambda *_: (log, None))
    bridge.remember("acp-a", CLOUD_ID)
    bridge.remember(f"seen:{CLOUD_ID}", "3")
    session = bridge.SESSIONS["acp-a"] = bridge.Session("/repo", "acp-a")
    session.cloud_id = CLOUD_ID
    session.reader = threading.current_thread()
    queue_events(session, RESULT, first=4)
    bridge.run_turn("acp-a", "and then")
    assert said == [MARKED]


def test_refusal_of_a_request_that_names_no_mode_still_shows(said, monkeypatch):
    """A session created by an earlier bridge: its request id holds no mode."""
    old_id = "set_permission_mode-11111111-2222-3333-4444-555555555555"
    start(monkeypatch, None, lambda _ids: [reply(old_id), RESULT])
    bridge.run_turn("acp-a", "go")
    assert said == [MARKED, f"[cloud] permission mode was not set: {REFUSAL}\n\n"]


@pytest.mark.parametrize("failed", ["stalled", "setup"])
def test_a_start_after_one_that_never_ran_still_names_the_mode(said, monkeypatch, failed):
    """The replacement session keeps what the start asked for."""
    broken = {"type": "result", "is_error": True, "errors": ["setup script failed"]}
    first = [] if failed == "stalled" else [broken]
    session = start(monkeypatch, "plan", lambda _ids: first)
    with pytest.raises(RuntimeError):
        bridge.run_turn("acp-a", "go")
    fresh = bridge.SESSIONS["acp-a"]
    assert fresh is not session
    said.clear()
    fresh.reader = threading.current_thread()
    queue_events(fresh, RESULT, first=4)
    bridge.run_turn("acp-a", "go")
    assert said == [MARKED, PLAN]
