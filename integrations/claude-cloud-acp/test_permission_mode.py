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


def _can_use_tool(request_id: str, tool_name: str, tool_input: dict | None = None) -> dict:
    return {
        "type": "control_request",
        "request_id": request_id,
        "request": {
            "subtype": "can_use_tool",
            "tool_name": tool_name,
            "input": tool_input or {},
            "tool_use_id": f"tu-{request_id}",
        },
    }


def _reattach_session(monkeypatch, log: list[dict], *, mode: str = "") -> bridge.Session:
    monkeypatch.setattr(bridge, "fetch_events", lambda *_: (list(log), None))
    bridge.remember("acp-re", CLOUD_ID)
    bridge.remember(f"seen:{CLOUD_ID}", "2")
    session = bridge.SESSIONS["acp-re"] = bridge.Session("/repo", "acp-re")
    session.cloud_id = CLOUD_ID
    session.reader = threading.current_thread()
    if mode:
        session.source["permission_mode"] = mode
    return session


@pytest.mark.usefixtures("said")
def test_reattach_answers_unanswered_mcp_can_use_tool_without_new_user_message(monkeypatch):
    log = [
        {"sequence_num": "1", "source": "client", "payload": {"type": "user", "message": {}}},
        {"sequence_num": "2", "payload": RESULT},
        {
            "sequence_num": "3",
            "source": "worker",
            "payload": _can_use_tool("req-mcp-1", "mcp__omnigent__sys_session_message", {"x": 1}),
        },
    ]
    session = _reattach_session(monkeypatch, log)
    session.mcp["omnigent"] = object()  # type: ignore[assignment]
    monkeypatch.setattr(bridge, "register_mcp", lambda *_: (3, False))
    delivered: list[tuple[str, str, dict]] = []
    done = threading.Event()

    def fake_deliver(cid: str, req_id: str, decision: dict) -> None:
        delivered.append((cid, req_id, decision))
        done.set()

    monkeypatch.setattr(bridge, "deliver", fake_deliver)
    assert bridge.backlog(session, "ping", "") is None
    queue_events(session, RESULT, first=4)
    assert bridge.run_turn("acp-re", "ping") == "end_turn"
    assert done.wait(timeout=2)
    assert delivered == [(CLOUD_ID, "req-mcp-1", {"behavior": "allow", "updatedInput": {"x": 1}})]


@pytest.mark.usefixtures("said")
def test_reattach_routes_unanswered_builtin_can_use_tool_through_approve(monkeypatch):
    log = [
        {"sequence_num": "1", "source": "client", "payload": {"type": "user", "message": {}}},
        {"sequence_num": "2", "payload": RESULT},
        {
            "sequence_num": "3",
            "source": "worker",
            "payload": _can_use_tool("req-bash-1", "Bash", {"command": "echo hi"}),
        },
    ]
    session = _reattach_session(monkeypatch, log)
    approved: list[tuple[str, dict, str]] = []
    delivered: list[tuple[str, str, dict]] = []
    done = threading.Event()

    def fake_approve(_s, tool: str, tool_input: dict, call_id: str) -> bool:
        approved.append((tool, tool_input, call_id))
        return True

    def fake_deliver(cid: str, req_id: str, decision: dict) -> None:
        delivered.append((cid, req_id, decision))
        done.set()

    monkeypatch.setattr(bridge, "approve", fake_approve)
    monkeypatch.setattr(bridge, "deliver", fake_deliver)
    queue_events(session, RESULT, first=4)
    assert bridge.run_turn("acp-re", "ping") == "end_turn"
    assert done.wait(timeout=2)
    assert approved == [("Bash", {"command": "echo hi"}, "tu-req-bash-1")]
    assert delivered == [
        (CLOUD_ID, "req-bash-1", {"behavior": "allow", "updatedInput": {"command": "echo hi"}})
    ]


@pytest.mark.usefixtures("said")
def test_reattach_skips_answered_and_cancelled_control_requests(monkeypatch):
    log = [
        {"sequence_num": "1", "source": "client", "payload": {"type": "user", "message": {}}},
        {"sequence_num": "2", "source": "worker", "payload": _can_use_tool("req-old", "Bash")},
        {"sequence_num": "3", "payload": RESULT},
        {"sequence_num": "4", "source": "worker", "payload": _can_use_tool("req-done", "Bash")},
        {"sequence_num": "5", "payload": reply("req-done", "success")},
        {"sequence_num": "6", "source": "worker", "payload": _can_use_tool("req-cancel", "Bash")},
        {
            "sequence_num": "7",
            "payload": {"type": "control_cancel_request", "request_id": "req-cancel"},
        },
        {"sequence_num": "8", "source": "worker", "payload": _can_use_tool("req-open", "Bash")},
    ]
    bridge.remember(f"seen:{CLOUD_ID}", "3")
    monkeypatch.setattr(bridge, "fetch_events", lambda *_: (list(log), None))
    bridge.remember("acp-re", CLOUD_ID)
    session = bridge.SESSIONS["acp-re"] = bridge.Session("/repo", "acp-re")
    session.cloud_id = CLOUD_ID
    session.reader = threading.current_thread()
    dispatched: list[str] = []
    done = threading.Event()

    def fake_answer(_s, payload: dict) -> None:
        dispatched.append(payload["request_id"])
        done.set()

    monkeypatch.setattr(bridge, "answer_control", fake_answer)
    queue_events(session, RESULT, first=9)
    assert bridge.run_turn("acp-re", "ping") == "end_turn"
    assert done.wait(timeout=2)
    assert dispatched == ["req-open"]


@pytest.mark.usefixtures("said")
def test_reattach_and_stream_reapply_permission_mode_without_looping(monkeypatch):
    init_e1 = {
        "type": "system",
        "subtype": "init",
        "permissionMode": "default",
        "worker_epoch": 1,
        "uuid": "u1",
    }
    log = [
        {"sequence_num": "1", "source": "client", "payload": {"type": "user", "message": {}}},
        {"sequence_num": "2", "payload": RESULT},
        {"sequence_num": "3", "payload": init_e1},
    ]
    posted: list[dict] = []
    monkeypatch.setattr(bridge, "post_event", lambda _cid, payload: posted.append(payload) or 10)
    session = _reattach_session(monkeypatch, log, mode="bypassPermissions")

    # Stream emits duplicate e1, matching e2, mismatching e3, refusal, and mismatching e4.
    queue_events(
        session,
        init_e1,
        {
            "type": "system",
            "subtype": "init",
            "permissionMode": "bypassPermissions",
            "worker_epoch": 2,
            "uuid": "u2",
        },
        {
            "type": "system",
            "subtype": "init",
            "permissionMode": "default",
            "worker_epoch": 3,
            "uuid": "u3",
        },
        reply("set_permission_mode-x-bypassPermissions"),
        {
            "type": "system",
            "subtype": "init",
            "permissionMode": "default",
            "worker_epoch": 4,
            "uuid": "u4",
        },
        RESULT,
        first=4,
    )
    assert bridge.run_turn("acp-re", "ping") == "end_turn"
    # Sent once on re-attach (e1) and once on e3; skipped duplicate e1, matching e2,
    # and post-refusal e4.
    assert len(posted) == 2
    assert all(
        p["request"] == {"subtype": "set_permission_mode", "mode": "bypassPermissions"}
        for p in posted
    )


@pytest.mark.usefixtures("said")
def test_reattach_does_not_resend_after_earlier_refusal(monkeypatch):
    log = [
        {"sequence_num": "1", "source": "client", "payload": {"type": "user", "message": {}}},
        {"sequence_num": "2", "payload": reply("set_permission_mode-x-bypassPermissions")},
        {"sequence_num": "3", "payload": RESULT},
        {
            "sequence_num": "4",
            "payload": {
                "type": "system",
                "subtype": "init",
                "permissionMode": "default",
                "worker_epoch": 2,
                "uuid": "u2",
            },
        },
    ]
    posted: list[dict] = []
    monkeypatch.setattr(bridge, "post_event", lambda _cid, payload: posted.append(payload) or 10)
    session = _reattach_session(monkeypatch, log, mode="bypassPermissions")
    queue_events(session, RESULT, first=5)
    assert bridge.run_turn("acp-re", "ping") == "end_turn"
    assert posted == []
    assert session.permission_mode_refused is True
