"""A start whose permission mode cannot be set says so in its reply; no other start does."""

import importlib.util
import sys
import threading
import time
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
    monkeypatch.setattr(bridge, "_session_status", lambda _cid: None)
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


def _mcp_message(request_id: str, server_name: str = "omnigent") -> dict:
    return {
        "type": "control_request",
        "request_id": request_id,
        "request": {
            "subtype": "mcp_message",
            "server_name": server_name,
            "message": {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {}},
        },
    }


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
    order: list[str] = []

    def fake_register(*_args):
        order.append("register_mcp")
        queue_events(session, RESULT, first=6)
        return 5, False

    monkeypatch.setattr(bridge, "register_mcp", fake_register)
    monkeypatch.setattr(
        bridge, "send_message", lambda *_: (order.append("send_message") or 5, False)
    )
    delivered: list[tuple[str, str, dict]] = []
    done = threading.Event()

    def fake_deliver(cid: str, req_id: str, decision: dict) -> None:
        order.append("deliver")
        delivered.append((cid, req_id, decision))
        queue_events(session, RESULT, first=4)
        done.set()

    monkeypatch.setattr(bridge, "deliver", fake_deliver)
    assert bridge.backlog(session, "ping", "") is None
    assert bridge.run_turn("acp-re", "ping") == "end_turn"
    assert done.wait(timeout=2)
    assert delivered == [(CLOUD_ID, "req-mcp-1", {"behavior": "allow", "updatedInput": {"x": 1}})]
    assert order.index("deliver") < order.index("register_mcp")


@pytest.mark.usefixtures("said")
def test_reattach_answers_pending_mcp_message_before_register_mcp(monkeypatch):
    log = [
        {"sequence_num": "1", "source": "client", "payload": {"type": "user", "message": {}}},
        {"sequence_num": "2", "payload": RESULT},
        {"sequence_num": "3", "source": "worker", "payload": _mcp_message("req-mcp-msg-1")},
    ]
    session = _reattach_session(monkeypatch, log)
    session.mcp["omnigent"] = object()  # type: ignore[assignment]
    order: list[str] = []
    done = threading.Event()

    def fake_answer(_s, payload: dict) -> None:
        order.append(f"answer:{payload['request_id']}")
        queue_events(session, RESULT, first=4)
        done.set()

    def fake_register(*_args):
        order.append("register_mcp")
        queue_events(session, RESULT, first=6)
        return 5, False

    monkeypatch.setattr(bridge, "answer_control", fake_answer)
    monkeypatch.setattr(bridge, "register_mcp", fake_register)
    monkeypatch.setattr(
        bridge, "send_message", lambda *_: (order.append("send_message") or 5, False)
    )
    assert bridge.backlog(session, "ping", "") is None
    assert bridge.run_turn("acp-re", "ping") == "end_turn"
    assert done.wait(timeout=2)
    assert order == ["answer:req-mcp-msg-1", "register_mcp", "send_message"]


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
        queue_events(session, RESULT, first=4)
        done.set()

    def fake_send(*_args):
        queue_events(session, RESULT, first=6)
        return 5, False

    monkeypatch.setattr(bridge, "approve", fake_approve)
    monkeypatch.setattr(bridge, "deliver", fake_deliver)
    monkeypatch.setattr(bridge, "send_message", fake_send)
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
        queue_events(session, RESULT, first=9)
        done.set()

    def fake_send(*_args):
        queue_events(session, RESULT, first=11)
        return 10, False

    monkeypatch.setattr(bridge, "answer_control", fake_answer)
    monkeypatch.setattr(bridge, "send_message", fake_send)
    assert bridge.run_turn("acp-re", "ping") == "end_turn"
    assert done.wait(timeout=2)
    assert dispatched == ["req-open"]


@pytest.mark.parametrize(
    "boundary",
    [
        {"type": "system", "subtype": "init", "permissionMode": "default"},
        {"type": "system", "subtype": "turn_handoff_available"},
        {"type": "env_manager_log", "data": "sandbox started"},
    ],
)
def test_scan_controls_settles_requests_from_dead_sandbox_epoch(boundary):
    events = [
        {"sequence_num": "1", "source": "worker", "payload": _mcp_message("stale-mcp")},
        {"sequence_num": "2", "source": "worker", "payload": _can_use_tool("stale-perm", "Bash")},
        {"sequence_num": "3", "source": "worker", "payload": boundary},
        {"sequence_num": "4", "source": "worker", "payload": _mcp_message("live-mcp")},
    ]
    pending, settled, _asked = bridge._scan_controls(events)
    assert [p["request_id"] for p in pending] == ["live-mcp"]
    assert {"stale-mcp", "stale-perm"} <= settled


@pytest.mark.usefixtures("said")
def test_reattach_does_not_replay_stale_mcp_message_before_restart(monkeypatch):
    log = [
        {"sequence_num": "1", "source": "client", "payload": {"type": "user", "message": {}}},
        {"sequence_num": "2", "payload": RESULT},
        {"sequence_num": "3", "source": "worker", "payload": _mcp_message("stale-1")},
        {
            "sequence_num": "4",
            "source": "worker",
            "payload": {"type": "system", "subtype": "turn_handoff_available"},
        },
    ]
    session = _reattach_session(monkeypatch, log)
    dispatched: list[str] = []
    monkeypatch.setattr(bridge, "answer_control", lambda _s, p: dispatched.append(p["request_id"]))
    queue_events(session, RESULT, first=5)
    assert bridge.run_turn("acp-re", "ping") == "end_turn"
    assert dispatched == []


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
def test_reattach_reapplies_permission_mode_without_stream_init(monkeypatch):
    log = [
        {"sequence_num": "1", "source": "client", "payload": {"type": "user", "message": {}}},
        {"sequence_num": "2", "payload": RESULT},
        {
            "sequence_num": "3",
            "payload": {
                "type": "system",
                "subtype": "init",
                "permissionMode": "default",
                "worker_epoch": 1,
                "uuid": "u1",
            },
        },
    ]
    posted: list[dict] = []
    monkeypatch.setattr(bridge, "post_event", lambda _cid, payload: posted.append(payload) or 10)
    session = _reattach_session(monkeypatch, log, mode="bypassPermissions")
    queue_events(session, RESULT, first=4)
    assert bridge.run_turn("acp-re", "ping") == "end_turn"
    assert len(posted) == 1
    assert posted[0]["request"] == {"subtype": "set_permission_mode", "mode": "bypassPermissions"}


@pytest.mark.usefixtures("said")
def test_reattach_does_not_resend_plan_mode(monkeypatch):
    log = [
        {"sequence_num": "1", "source": "client", "payload": {"type": "user", "message": {}}},
        {"sequence_num": "2", "payload": RESULT},
        {
            "sequence_num": "3",
            "payload": {
                "type": "system",
                "subtype": "init",
                "permissionMode": "default",
                "worker_epoch": 1,
                "uuid": "u1",
            },
        },
    ]
    posted: list[dict] = []
    monkeypatch.setattr(bridge, "post_event", lambda _cid, payload: posted.append(payload) or 10)
    session = _reattach_session(monkeypatch, log, mode="plan")
    queue_events(session, RESULT, first=4)
    assert bridge.run_turn("acp-re", "ping") == "end_turn"
    assert posted == []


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


def test_permission_mode_refused_matches_mode_suffix():
    events = [
        {"sequence_num": "1", "payload": reply("set_permission_mode-x-auto")},
    ]
    assert bridge._permission_mode_refused(events, "auto") is True
    assert bridge._permission_mode_refused(events, "bypassPermissions") is False
    assert bridge._permission_mode_refused(events) is True


@pytest.mark.usefixtures("said")
def test_reattach_follows_from_last_fetched_event_closing_gap(monkeypatch):
    log = [
        {"sequence_num": "1", "source": "client", "payload": {"type": "user", "message": {}}},
        {"sequence_num": "2", "payload": RESULT},
    ]
    monkeypatch.setattr(bridge, "fetch_events", lambda *_: (list(log), None))
    bridge.remember("acp-gap", CLOUD_ID)
    bridge.remember(f"seen:{CLOUD_ID}", "2")
    session = bridge.SESSIONS["acp-gap"] = bridge.Session("/repo", "acp-gap")
    session.cloud_id = CLOUD_ID
    answered: list[str] = []
    done = threading.Event()

    def fake_answer(_s, payload: dict) -> None:
        answered.append(payload["request_id"])
        done.set()

    def fake_send(*_args):
        # A control_request arrives after fetch_events and before the posted message.
        log.append(
            {"sequence_num": "3", "source": "worker", "payload": _can_use_tool("gap", "Bash")}
        )
        log.append(
            {"sequence_num": "4", "source": "client", "payload": {"type": "user", "message": {}}}
        )
        log.append({"sequence_num": "5", "source": "worker", "payload": RESULT})
        return 4, False

    def fake_stream(_cid, after):
        for event in list(log):
            if int(event["sequence_num"]) > after:
                yield event

    monkeypatch.setattr(bridge, "answer_control", fake_answer)
    monkeypatch.setattr(bridge, "send_message", fake_send)
    monkeypatch.setattr(bridge, "stream_events", fake_stream)
    assert bridge.run_turn("acp-gap", "new") == "end_turn"
    assert done.wait(timeout=2)
    assert answered == ["gap"]
    session.detached.set()


def test_reapply_permission_mode_retries_after_post_failure(monkeypatch):
    import urllib.error

    session = bridge.Session("/repo", "acp-retry")
    session.cloud_id = CLOUD_ID
    session.source["permission_mode"] = "bypassPermissions"
    init_payload = {
        "type": "system",
        "subtype": "init",
        "permissionMode": "default",
        "worker_epoch": 1,
        "uuid": "u1",
    }
    posted: list[dict] = []

    def fail_post(*_args):
        raise urllib.error.URLError("no route")

    monkeypatch.setattr(bridge, "post_event", fail_post)
    assert bridge.reapply_permission_mode(session, init_payload, 1) is False
    monkeypatch.setattr(bridge, "post_event", lambda _cid, payload: posted.append(payload) or 9)
    assert bridge.reapply_permission_mode(session, init_payload, 1) is True
    assert len(posted) == 1


@pytest.mark.usefixtures("said")
def test_reattach_survives_failed_mode_post(monkeypatch):
    import urllib.error

    log = [
        {"sequence_num": "1", "source": "client", "payload": {"type": "user", "message": {}}},
        {"sequence_num": "2", "payload": RESULT},
        {
            "sequence_num": "3",
            "payload": {
                "type": "system",
                "subtype": "init",
                "permissionMode": "default",
                "worker_epoch": 1,
                "uuid": "u1",
            },
        },
    ]

    def fail_post(*_args):
        raise urllib.error.URLError("no route")

    monkeypatch.setattr(bridge, "post_event", fail_post)
    session = _reattach_session(monkeypatch, log, mode="bypassPermissions")
    queue_events(session, RESULT, first=4)
    assert bridge.run_turn("acp-re", "ping") == "end_turn"


@pytest.mark.usefixtures("said")
def test_reattach_fetches_events_once(monkeypatch):
    log = [
        {"sequence_num": "1", "source": "client", "payload": {"type": "user", "message": {}}},
        {"sequence_num": "2", "payload": RESULT},
    ]
    fetches = 0

    def counting_fetch(*_args):
        nonlocal fetches
        fetches += 1
        return list(log), None

    monkeypatch.setattr(bridge, "fetch_events", counting_fetch)
    bridge.remember("acp-fetch", CLOUD_ID)
    bridge.remember(f"seen:{CLOUD_ID}", "2")
    session = bridge.SESSIONS["acp-fetch"] = bridge.Session("/repo", "acp-fetch")
    session.cloud_id = CLOUD_ID
    session.reader = threading.current_thread()
    queue_events(session, RESULT, first=4)
    assert bridge.run_turn("acp-fetch", "ping") == "end_turn"
    assert fetches == 1


def test_reattach_surviving_mutant_guards(monkeypatch):
    # m12: detached session skips dispatch
    session = bridge.Session("/repo", "acp-m")
    session.cloud_id = CLOUD_ID
    session.detached.set()
    called: list[str] = []
    monkeypatch.setattr(bridge, "answer_control", lambda _s, p: called.append(p["request_id"]))
    assert session.dispatch_control(_can_use_tool("d1", "Bash")) is False
    assert called == []

    # m14: init without permissionMode does not send
    session.detached.clear()
    session.source["permission_mode"] = "bypassPermissions"
    posted: list[dict] = []
    monkeypatch.setattr(bridge, "post_event", lambda _cid, payload: posted.append(payload) or 9)
    assert (
        bridge.reapply_permission_mode(
            session, {"type": "system", "subtype": "init", "uuid": "no-mode"}, 1
        )
        is False
    )
    assert posted == []

    # m15: dispatch_control marks request id in answering synchronously before Thread.start
    with monkeypatch.context() as no_start:
        no_start.setattr(threading.Thread, "start", lambda _self: None)
        assert session.dispatch_control(_can_use_tool("a1", "Bash")) is True
        assert "a1" in session.answering
    session.answering.discard("a1")

    # m16, n15: reset_unstarted clears dispatched_controls, seen_init_keys, and refused flag
    assert "a1" in session.dispatched_controls
    session.seen_init_keys.add(("epoch", "u1"))
    session.permission_mode_refused = True
    session.reset_unstarted()
    assert not session.dispatched_controls
    assert not session.seen_init_keys
    assert session.permission_mode_refused is False

    # n16: matching system:init marks its key in seen_init_keys
    session.cloud_id = CLOUD_ID
    session.source["permission_mode"] = "bypassPermissions"
    assert (
        bridge.reapply_permission_mode(
            session,
            {
                "type": "system",
                "subtype": "init",
                "permissionMode": "bypassPermissions",
                "worker_epoch": 7,
                "uuid": "match-7",
            },
            7,
        )
        is False
    )
    assert (7, "match-7") in session.seen_init_keys

    # n19: reapply_permission_mode posts nothing when detached
    session.detached.set()
    posted.clear()
    assert (
        bridge.reapply_permission_mode(
            session,
            {
                "type": "system",
                "subtype": "init",
                "permissionMode": "default",
                "worker_epoch": 8,
                "uuid": "detached-8",
            },
            8,
        )
        is False
    )
    assert posted == []
    session.detached.clear()

    # m17: subagent result does not settle parent control requests
    events = [
        {"sequence_num": "1", "source": "worker", "payload": _can_use_tool("parent-req", "Bash")},
        {
            "sequence_num": "2",
            "source": "worker",
            "payload": {**RESULT, "parent_tool_use_id": "sub"},
        },
    ]
    pending, settled, _asked = bridge._scan_controls(events)
    assert [p["request_id"] for p in pending] == ["parent-req"]
    assert "parent-req" not in settled

    # m19: newest system:init wins over an older one
    inits = [
        {
            "sequence_num": "1",
            "payload": {"type": "system", "subtype": "init", "permissionMode": "default"},
        },
        {
            "sequence_num": "5",
            "payload": {
                "type": "system",
                "subtype": "init",
                "permissionMode": "bypassPermissions",
            },
        },
    ]
    latest = bridge._latest_init(inits)
    assert latest is not None and latest[0] == 5
    assert latest[1]["permissionMode"] == "bypassPermissions"


def test_session_status_helper_handles_errors_and_values(monkeypatch):
    import urllib.error

    paths: list[str] = []
    logged: list[str] = []
    monkeypatch.setattr(bridge, "log", logged.append)

    def fake_api(path: str, reply_obj: object) -> object:
        paths.append(path)
        return reply_obj

    monkeypatch.setattr(bridge, "call_api", lambda p: fake_api(p, {"session_status": "idle"}))
    assert bridge._session_status(CLOUD_ID) == "idle"
    assert paths == [f"/v1/sessions/{CLOUD_ID}"]
    assert logged == []

    monkeypatch.setattr(bridge, "call_api", lambda p: fake_api(p, {"other": 1}))
    assert bridge._session_status(CLOUD_ID) is None
    assert len(logged) == 1 and "missing" in logged[-1]

    monkeypatch.setattr(bridge, "call_api", lambda p: fake_api(p, {"session_status": 123}))
    assert bridge._session_status(CLOUD_ID) is None
    assert len(logged) == 2 and "missing" in logged[-1]

    def boom(path: str):
        paths.append(path)
        raise urllib.error.URLError("offline")

    monkeypatch.setattr(bridge, "call_api", boom)
    assert bridge._session_status(CLOUD_ID) is None
    assert len(logged) == 3 and "unavailable" in logged[-1]
    assert all(p == f"/v1/sessions/{CLOUD_ID}" for p in paths)


@pytest.mark.usefixtures("said")
@pytest.mark.parametrize("status", ["idle", "archived", "completed", "failed"])
def test_reattach_skips_pending_when_session_status_not_live(monkeypatch, status):
    log = [
        {"sequence_num": "1", "source": "client", "payload": {"type": "user", "message": {}}},
        {"sequence_num": "2", "payload": RESULT},
        {"sequence_num": "3", "source": "worker", "payload": _mcp_message("stale-idle-1")},
    ]
    session = _reattach_session(monkeypatch, log)
    monkeypatch.setattr(bridge, "call_api", lambda _p: {"session_status": status})
    monkeypatch.setattr(
        bridge,
        "_session_status",
        lambda cid: bridge.call_api(f"/v1/sessions/{cid}").get("session_status"),
    )
    dispatched: list[str] = []
    sent: list[str] = []
    follows: list[tuple[int, frozenset[str]]] = []
    monkeypatch.setattr(bridge, "answer_control", lambda _s, p: dispatched.append(p["request_id"]))
    monkeypatch.setattr(
        session, "follow", lambda after, settled=frozenset(): follows.append((after, settled))
    )

    def fake_send(_cid, text):
        sent.append(text)
        queue_events(session, RESULT, first=5)
        return 4, False

    monkeypatch.setattr(bridge, "send_message", fake_send)
    assert bridge.run_turn("acp-re", "new-msg") == "end_turn"
    assert dispatched == []
    assert sent == ["new-msg"]
    assert follows == [(3, frozenset({"stale-idle-1"}))]


@pytest.mark.usefixtures("said")
@pytest.mark.parametrize("status", ["running", "requires_action"])
def test_reattach_answers_pending_when_session_status_live(monkeypatch, status):
    log = [
        {"sequence_num": "1", "source": "client", "payload": {"type": "user", "message": {}}},
        {"sequence_num": "2", "payload": RESULT},
        {"sequence_num": "3", "source": "worker", "payload": _mcp_message("live-1")},
    ]
    session = _reattach_session(monkeypatch, log)
    monkeypatch.setattr(bridge, "_session_status", lambda _cid: status)
    answered: list[str] = []
    done = threading.Event()

    def fake_answer(_s, payload: dict) -> None:
        answered.append(payload["request_id"])
        queue_events(session, RESULT, first=4)
        done.set()

    def fake_send(*_args):
        queue_events(session, RESULT, first=6)
        return 5, False

    monkeypatch.setattr(bridge, "answer_control", fake_answer)
    monkeypatch.setattr(bridge, "send_message", fake_send)
    assert bridge.run_turn("acp-re", "ping") == "end_turn"
    assert done.wait(timeout=2)
    assert answered == ["live-1"]


@pytest.mark.usefixtures("said")
def test_reattach_pending_cutoff_falls_through_to_send_message(monkeypatch):
    log = [
        {"sequence_num": "1", "source": "client", "payload": {"type": "user", "message": {}}},
        {"sequence_num": "2", "payload": RESULT},
        {"sequence_num": "3", "source": "worker", "payload": _can_use_tool("dead-open-1", "Bash")},
    ]
    session = _reattach_session(monkeypatch, log)
    monkeypatch.setattr(bridge, "_session_status", lambda _cid: "requires_action")
    monkeypatch.setattr(bridge, "CUT_OFF_GRACE_S", 1)
    monkeypatch.setattr(bridge, "STALL_TIMEOUT_S", 5)
    sent: list[str] = []
    done = threading.Event()

    def fake_answer(_s, _payload: dict) -> None:
        # New CLI announces itself without ever sending a result for the dead turn.
        queue_events(session, {"type": "system", "subtype": "turn_handoff_available"}, first=4)
        done.set()

    def fake_events_while_alive():
        yield session.events.get(timeout=2)
        yield None  # quiet tick triggers cut-off after CUT_OFF_GRACE_S
        yield session.events.get(timeout=2)

    def fake_send(_cid, text):
        sent.append(text)
        queue_events(session, RESULT, first=6)
        return 5, False

    monkeypatch.setattr(bridge, "answer_control", fake_answer)
    monkeypatch.setattr(session, "events_while_alive", fake_events_while_alive)
    monkeypatch.setattr(bridge, "send_message", fake_send)
    assert bridge.run_turn("acp-re", "after-cutoff") == "end_turn"
    assert done.wait(timeout=2)
    assert sent == ["after-cutoff"]


@pytest.mark.usefixtures("said")
@pytest.mark.parametrize(
    "payload",
    [
        _can_use_tool("req-wait-perm", "mcp__omnigent__sys_session_message", {"x": 1}),
        _mcp_message("req-wait-mcp"),
    ],
)
def test_reattach_waits_for_pending_turn_result_before_sending(monkeypatch, payload):
    log = [
        {"sequence_num": "1", "source": "client", "payload": {"type": "user", "message": {}}},
        {"sequence_num": "2", "payload": RESULT},
        {"sequence_num": "3", "source": "worker", "payload": payload},
    ]
    session = _reattach_session(monkeypatch, log)
    session.mcp["omnigent"] = object()  # type: ignore[assignment]
    answered = threading.Event()
    registered = threading.Event()
    sent = threading.Event()
    outcome: dict[str, object] = {}

    def fake_answer(_s, _payload: dict) -> None:
        answered.set()

    def fake_register(*_args):
        registered.set()
        queue_events(session, RESULT, first=6)
        return 5, False

    def fake_send(*_args):
        sent.set()
        return 5, False

    monkeypatch.setattr(bridge, "answer_control", fake_answer)
    monkeypatch.setattr(bridge, "register_mcp", fake_register)
    monkeypatch.setattr(bridge, "send_message", fake_send)
    monkeypatch.setattr(bridge, "STALL_TIMEOUT_S", 5)

    def run() -> None:
        try:
            outcome["stop"] = bridge.run_turn("acp-re", "ping")
        except BaseException as exc:  # noqa: BLE001
            outcome["error"] = exc

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    assert answered.wait(timeout=2)
    assert not registered.wait(timeout=0.1)
    assert not sent.is_set()
    queue_events(session, RESULT, first=4)
    worker.join(timeout=3)
    assert not worker.is_alive()
    assert "error" not in outcome
    assert outcome["stop"] == "end_turn"
    assert registered.is_set()
    assert sent.is_set()


@pytest.mark.usefixtures("said")
def test_reattach_cancel_during_pending_turn_returns_cancelled_without_sending(monkeypatch):
    log = [
        {"sequence_num": "1", "source": "client", "payload": {"type": "user", "message": {}}},
        {"sequence_num": "2", "payload": RESULT},
        {"sequence_num": "3", "source": "worker", "payload": _can_use_tool("req-c", "Bash")},
    ]
    session = _reattach_session(monkeypatch, log)
    sent: list[str] = []
    monkeypatch.setattr(bridge, "interrupt", lambda _cid: None)
    monkeypatch.setattr(bridge, "send_message", lambda _cid, text: (sent.append(text) or 5, False))
    done = threading.Event()

    def fake_answer(_s, _payload: dict) -> None:
        session.cancelled.set()
        queue_events(session, RESULT, first=4)
        done.set()

    monkeypatch.setattr(bridge, "answer_control", fake_answer)
    assert bridge.run_turn("acp-re", "never-sent") == "cancelled"
    assert done.wait(timeout=2)
    assert sent == []


@pytest.mark.usefixtures("said")
@pytest.mark.parametrize(
    ("history_refusal", "stream_refusal", "expected_posts"),
    [
        ("auto", None, 1),
        (None, "auto", 1),
        ("bypassPermissions", None, 0),
    ],
)
def test_reattach_refusal_mode_matching_end_to_end(
    monkeypatch, history_refusal, stream_refusal, expected_posts
):
    init_default = {
        "type": "system",
        "subtype": "init",
        "permissionMode": "default",
        "worker_epoch": 2,
        "uuid": "u2",
    }
    log = [
        {"sequence_num": "1", "source": "client", "payload": {"type": "user", "message": {}}},
    ]
    if history_refusal:
        log.append(
            {"sequence_num": "2", "payload": reply(f"set_permission_mode-x-{history_refusal}")}
        )
    log.append({"sequence_num": "3", "payload": RESULT})
    if history_refusal:
        log.append({"sequence_num": "4", "payload": init_default})
    monkeypatch.setattr(bridge, "fetch_events", lambda *_: (list(log), None))
    bridge.remember("acp-ref", CLOUD_ID)
    bridge.remember(f"seen:{CLOUD_ID}", str(len(log)))
    session = bridge.SESSIONS["acp-ref"] = bridge.Session("/repo", "acp-ref")
    session.cloud_id = CLOUD_ID
    session.source["permission_mode"] = "bypassPermissions"
    session.reader = threading.current_thread()
    posted: list[dict] = []
    monkeypatch.setattr(bridge, "post_event", lambda _cid, payload: posted.append(payload) or 9)
    stream = []
    if stream_refusal:
        stream.append(reply(f"set_permission_mode-x-{stream_refusal}"))
        stream.append(init_default)
    stream.append(RESULT)
    queue_events(session, *stream, first=len(log) + 2)
    assert bridge.run_turn("acp-ref", "go") == "end_turn"
    assert len(posted) == expected_posts


@pytest.mark.usefixtures("said")
def test_reattach_pending_follow_uses_earliest_minus_one_and_settled(monkeypatch):
    log = [
        {"sequence_num": "1", "source": "client", "payload": {"type": "user", "message": {}}},
        {"sequence_num": "2", "source": "worker", "payload": _can_use_tool("settled-1", "Bash")},
        {"sequence_num": "3", "payload": RESULT},
        {"sequence_num": "4", "source": "worker", "payload": _can_use_tool("open-first", "Bash")},
        {"sequence_num": "5", "source": "worker", "payload": _mcp_message("open-second")},
    ]
    bridge.remember("acp-f", CLOUD_ID)
    bridge.remember(f"seen:{CLOUD_ID}", "3")
    monkeypatch.setattr(bridge, "fetch_events", lambda *_: (list(log), None))
    session = bridge.SESSIONS["acp-f"] = bridge.Session("/repo", "acp-f")
    session.cloud_id = CLOUD_ID
    session.reader = threading.current_thread()
    follows: list[tuple[int, frozenset[str]]] = []
    monkeypatch.setattr(
        session, "follow", lambda after, settled=frozenset(): follows.append((after, settled))
    )
    done = threading.Event()

    def fake_answer(_s, payload: dict) -> None:
        if payload["request_id"] == "open-first":
            queue_events(session, RESULT, first=6)
            done.set()

    def fake_send(*_args):
        queue_events(session, RESULT, first=8)
        return 7, False

    monkeypatch.setattr(bridge, "answer_control", fake_answer)
    monkeypatch.setattr(bridge, "send_message", fake_send)
    assert bridge.run_turn("acp-f", "ping") == "end_turn"
    assert done.wait(timeout=2)
    assert follows == [(3, frozenset({"settled-1"})), (5, frozenset({"settled-1"}))]


@pytest.mark.usefixtures("said")
def test_reattach_gap_follow_uses_min_after_and_passes_settled(monkeypatch):
    log = [
        {"sequence_num": "1", "source": "client", "payload": {"type": "user", "message": {}}},
        {"sequence_num": "2", "source": "worker", "payload": _can_use_tool("settled-2", "Bash")},
        {"sequence_num": "10", "payload": RESULT},
    ]
    bridge.remember("acp-min", CLOUD_ID)
    bridge.remember(f"seen:{CLOUD_ID}", "10")
    monkeypatch.setattr(bridge, "fetch_events", lambda *_: (list(log), None))
    session = bridge.SESSIONS["acp-min"] = bridge.Session("/repo", "acp-min")
    session.cloud_id = CLOUD_ID
    session.reader = threading.current_thread()
    follows: list[tuple[int, frozenset[str]]] = []
    monkeypatch.setattr(
        session, "follow", lambda after, settled=frozenset(): follows.append((after, settled))
    )

    def fake_send(*_args):
        queue_events(session, RESULT, first=11)
        return 4, False

    monkeypatch.setattr(bridge, "send_message", fake_send)
    assert bridge.run_turn("acp-min", "ping") == "end_turn"
    assert follows == [(4, frozenset({"settled-2"}))]


@pytest.mark.usefixtures("said")
def test_reattach_pending_cutoff_ignores_system_status(monkeypatch):
    init_default = {
        "type": "system",
        "subtype": "init",
        "permissionMode": "default",
        "worker_epoch": 1,
        "uuid": "u-init",
    }
    log = [
        {"sequence_num": "1", "source": "client", "payload": {"type": "user", "message": {}}},
        {"sequence_num": "2", "payload": init_default},
        {"sequence_num": "3", "payload": RESULT},
        {"sequence_num": "4", "source": "worker", "payload": _can_use_tool("dead-sys-1", "Bash")},
    ]
    session = _reattach_session(monkeypatch, log)
    session.source["permission_mode"] = "bypassPermissions"
    monkeypatch.setattr(bridge, "_session_status", lambda _cid: "requires_action")
    monkeypatch.setattr(bridge, "CUT_OFF_GRACE_S", 0.05)
    monkeypatch.setattr(bridge, "STALL_TIMEOUT_S", 5)
    posted: list[dict] = []
    monkeypatch.setattr(bridge, "post_event", lambda _cid, payload: posted.append(payload) or 5)
    sent: list[str] = []
    done = threading.Event()

    def fake_answer(_s, _payload: dict) -> None:
        queue_events(
            session,
            {"type": "system", "subtype": "turn_handoff_available"},
            {"type": "control_response", "response": {"subtype": "success", "request_id": "r1"}},
            {"type": "system", "subtype": "status", "status": None},
            first=6,
        )
        done.set()

    def fake_events_while_alive():
        yield session.events.get(timeout=2)
        yield session.events.get(timeout=2)
        yield session.events.get(timeout=2)
        time.sleep(0.06)
        yield None  # quiet tick triggers cut-off after CUT_OFF_GRACE_S
        yield session.events.get(timeout=2)

    def fake_send(_cid, text):
        sent.append(text)
        queue_events(session, RESULT, first=10)
        return 9, False

    monkeypatch.setattr(bridge, "answer_control", fake_answer)
    monkeypatch.setattr(session, "events_while_alive", fake_events_while_alive)
    monkeypatch.setattr(bridge, "send_message", fake_send)
    assert bridge.run_turn("acp-re", "after-status") == "end_turn"
    assert done.wait(timeout=2)
    assert sent == ["after-status"]
    assert any(p.get("request", {}).get("subtype") == "set_permission_mode" for p in posted)


@pytest.mark.usefixtures("said")
def test_reattach_behind_cutoff_ignores_system_status(monkeypatch):
    init_default = {
        "type": "system",
        "subtype": "init",
        "permissionMode": "default",
        "worker_epoch": 1,
        "uuid": "u-init",
    }
    log = [
        {"sequence_num": "1", "source": "client", "payload": {"type": "user", "message": {}}},
        {"sequence_num": "2", "payload": init_default},
        {"sequence_num": "3", "payload": RESULT},
        {
            "sequence_num": "4",
            "source": "client",
            "payload": {"type": "user", "message": {"role": "user", "content": "unmirrored"}},
        },
        {
            "sequence_num": "5",
            "source": "worker",
            "payload": {"type": "assistant", "message": {"content": []}},
        },
        {"sequence_num": "6", "source": "worker", "payload": _can_use_tool("dead-beh-1", "Bash")},
    ]
    session = _reattach_session(monkeypatch, log)
    bridge.remember(f"seen:{CLOUD_ID}", "3")
    session.source["permission_mode"] = "bypassPermissions"
    monkeypatch.setattr(bridge, "_session_status", lambda _cid: "requires_action")
    monkeypatch.setattr(bridge, "CUT_OFF_GRACE_S", 0.05)
    monkeypatch.setattr(bridge, "STALL_TIMEOUT_S", 5)
    posted: list[dict] = []
    monkeypatch.setattr(bridge, "post_event", lambda _cid, payload: posted.append(payload) or 7)
    sent: list[str] = []
    done = threading.Event()

    def fake_answer(_s, _payload: dict) -> None:
        queue_events(
            session,
            {"type": "assistant", "message": {"content": []}},
            {"type": "system", "subtype": "turn_handoff_available"},
            {"type": "control_response", "response": {"subtype": "success", "request_id": "r2"}},
            {"type": "system", "subtype": "status", "status": None},
            first=8,
        )
        done.set()

    def fake_events_while_alive():
        for _ in range(4):
            yield session.events.get(timeout=2)
        time.sleep(0.06)
        yield None  # quiet tick triggers cut-off after CUT_OFF_GRACE_S
        yield session.events.get(timeout=2)

    def fake_send(_cid, text):
        sent.append(text)
        queue_events(session, RESULT, first=13)
        return 12, False

    monkeypatch.setattr(bridge, "answer_control", fake_answer)
    monkeypatch.setattr(session, "events_while_alive", fake_events_while_alive)
    monkeypatch.setattr(bridge, "send_message", fake_send)
    assert bridge.run_turn("acp-re", "after-behind-status") == "end_turn"
    assert done.wait(timeout=2)
    assert sent == ["after-behind-status"]
    assert any(p.get("request", {}).get("subtype") == "set_permission_mode" for p in posted)


@pytest.mark.usefixtures("said")
def test_reattach_behind_skips_stale_controls_when_session_status_idle(monkeypatch):
    stale_ids = [f"stale-{n}" for n in range(10)]
    init_default = {
        "type": "system",
        "subtype": "init",
        "permissionMode": "default",
        "worker_epoch": 1,
        "uuid": "u-init",
    }
    log = [
        {"sequence_num": "1", "source": "client", "payload": {"type": "user", "message": {}}},
        {"sequence_num": "2", "payload": init_default},
        {"sequence_num": "3", "payload": RESULT},
        {
            "sequence_num": "4",
            "source": "client",
            "payload": {
                "type": "user",
                "message": {"role": "user", "content": "finished-unmirrored"},
            },
        },
        {"sequence_num": "5", "payload": RESULT},
        *[
            {
                "sequence_num": str(6 + n),
                "source": "worker",
                "payload": _mcp_message(req_id),
            }
            for n, req_id in enumerate(stale_ids)
        ],
    ]
    session = _reattach_session(monkeypatch, log)
    bridge.remember(f"seen:{CLOUD_ID}", "3")
    session.source["permission_mode"] = "bypassPermissions"

    order: list[str] = []

    def fake_status(_cid: str) -> str:
        order.append("status")
        return "idle"

    def fake_reapply(*_args, **_kwargs) -> bool:
        order.append("reapply")
        return False

    monkeypatch.setattr(bridge, "_session_status", fake_status)
    monkeypatch.setattr(bridge, "reapply_permission_mode", fake_reapply)
    dispatched: list[str] = []
    follows: list[tuple[int, frozenset[str]]] = []
    sent: list[str] = []
    monkeypatch.setattr(bridge, "answer_control", lambda _s, p: dispatched.append(p["request_id"]))
    monkeypatch.setattr(
        session, "follow", lambda after, settled=frozenset(): follows.append((after, settled))
    )

    def fake_send(_cid, text):
        sent.append(text)
        queue_events(session, RESULT, first=17)
        return 16, False

    monkeypatch.setattr(bridge, "send_message", fake_send)
    queue_events(session, RESULT, first=5)
    assert bridge.run_turn("acp-re", "new-after-stale") == "end_turn"
    assert order == ["status", "reapply"]
    assert dispatched == []
    assert sent == ["new-after-stale"]
    expected_skipped = frozenset(stale_ids)
    assert follows == [(4, expected_skipped), (15, expected_skipped)]


@pytest.mark.usefixtures("said")
@pytest.mark.parametrize(
    "pending_payload",
    [
        _can_use_tool("open-beh-perm", "Bash"),
        _mcp_message("open-beh-mcp"),
    ],
)
def test_reattach_open_behind_turn_answers_pending_when_session_status_idle(
    monkeypatch, pending_payload
):
    log = [
        {"sequence_num": "1", "source": "client", "payload": {"type": "user", "message": {}}},
        {"sequence_num": "2", "payload": RESULT},
        {
            "sequence_num": "3",
            "source": "client",
            "payload": {"type": "user", "message": {"role": "user", "content": "open-unmirrored"}},
        },
        {
            "sequence_num": "4",
            "source": "worker",
            "payload": {"type": "assistant", "message": {"content": []}},
        },
        {"sequence_num": "5", "source": "worker", "payload": pending_payload},
    ]
    session = _reattach_session(monkeypatch, log)
    bridge.remember(f"seen:{CLOUD_ID}", "2")
    monkeypatch.setattr(bridge, "_session_status", lambda _cid: "idle")
    answered: list[str] = []
    sent: list[str] = []
    done = threading.Event()

    def fake_answer(_s, payload: dict) -> None:
        answered.append(payload["request_id"])
        queue_events(session, RESULT, first=6)
        done.set()

    def fake_send(_cid, text):
        sent.append(text)
        queue_events(session, RESULT, first=8)
        return 7, False

    monkeypatch.setattr(bridge, "answer_control", fake_answer)
    monkeypatch.setattr(bridge, "send_message", fake_send)
    assert bridge.run_turn("acp-re", "new-after-open-idle") == "end_turn"
    assert done.wait(timeout=2)
    assert answered == [pending_payload["request_id"]]
    assert sent == ["new-after-open-idle"]


@pytest.mark.usefixtures("said")
def test_reattach_pending_cutoff_canceled_by_system_init(monkeypatch):
    log = [
        {"sequence_num": "1", "source": "client", "payload": {"type": "user", "message": {}}},
        {"sequence_num": "2", "payload": RESULT},
        {"sequence_num": "3", "source": "worker", "payload": _can_use_tool("live-sys-1", "Bash")},
    ]
    session = _reattach_session(monkeypatch, log)
    monkeypatch.setattr(bridge, "_session_status", lambda _cid: "requires_action")
    monkeypatch.setattr(bridge, "CUT_OFF_GRACE_S", 0.05)
    monkeypatch.setattr(bridge, "STALL_TIMEOUT_S", 5)
    thoughts: list[str] = []
    monkeypatch.setattr(bridge, "thought", lambda _acp, msg, *_args: thoughts.append(msg))
    sent: list[str] = []
    done = threading.Event()
    saw_result = False

    def fake_answer(_s, _payload: dict) -> None:
        queue_events(
            session,
            {"type": "system", "subtype": "turn_handoff_available"},
            {
                "type": "system",
                "subtype": "init",
                "permissionMode": "default",
                "worker_epoch": 2,
                "uuid": "u-new",
            },
            RESULT,
            first=4,
        )
        done.set()

    def fake_events_while_alive():
        nonlocal saw_result
        yield session.events.get(timeout=2)  # turn_handoff_available -> quiet = 0
        yield session.events.get(timeout=2)  # system:init -> quiet = None
        time.sleep(0.06)
        yield None  # must NOT trigger cut-off
        res = session.events.get(timeout=2)
        saw_result = True
        yield res
        yield session.events.get(timeout=2)

    def fake_send(_cid, text):
        assert saw_result, "cut off before RESULT arrived"
        sent.append(text)
        queue_events(session, RESULT, first=8)
        return 7, False

    monkeypatch.setattr(bridge, "answer_control", fake_answer)
    monkeypatch.setattr(session, "events_while_alive", fake_events_while_alive)
    monkeypatch.setattr(bridge, "send_message", fake_send)
    assert bridge.run_turn("acp-re", "after-init") == "end_turn"
    assert done.wait(timeout=2)
    assert sent == ["after-init"]
    assert not any("cut the turn off" in msg for msg in thoughts)
