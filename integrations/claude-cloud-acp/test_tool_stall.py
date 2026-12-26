"""An open tool call gets a longer stall limit than a cloud session that is just silent.

The waits run on a fake clock, so the limits here are the real ones.
"""

from __future__ import annotations

import importlib.util
import queue
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

_BRIDGE_PATH = Path(__file__).with_name("claude_cloud_acp.py")


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, _BRIDGE_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


bridge = _load("claude_cloud_acp_tool_stall")

STALL, TOOL_STALL, FIRST_TURN = 1800, 5400, 600


def _use(*calls: str, parent: str | None = None) -> dict:
    blocks = [{"type": "tool_use", "id": call, "name": "Bash", "input": {}} for call in calls]
    return {
        "type": "assistant",
        "parent_tool_use_id": parent,
        "message": {"content": blocks},
    }


def _result(call: str, parent: str | None = None) -> dict:
    block = {"type": "tool_result", "tool_use_id": call, "content": "done"}
    return {"type": "user", "parent_tool_use_id": parent, "message": {"content": [block]}}


_TEXT = {"type": "assistant", "message": {"content": [{"type": "text", "text": "hm"}]}}
_END = {"type": "result"}


class Script:
    """A session's event queue: each payload arrives at its second of a clock it also drives."""

    def __init__(self, *arrivals: tuple[float, dict]) -> None:
        self.now = 0.0
        self.arrivals = [
            (at, {"sequence_num": str(number), "payload": payload})
            for number, (at, payload) in enumerate(arrivals, 1)
        ]

    def get(self, timeout: float) -> dict:
        if self.arrivals and self.arrivals[0][0] <= self.now + timeout:
            at, event = self.arrivals.pop(0)
            self.now = max(self.now, at)
            return event
        self.now += timeout
        raise queue.Empty

    def monotonic(self) -> float:
        return self.now


@pytest.fixture
def play(monkeypatch: pytest.MonkeyPatch):
    """Start a session on a scripted stream; returns it and its script."""
    monkeypatch.setattr(bridge, "STALL_TIMEOUT_S", float(STALL))
    monkeypatch.setattr(bridge, "TOOL_STALL_TIMEOUT_S", float(TOOL_STALL))
    monkeypatch.setattr(bridge, "FIRST_TURN_TIMEOUT_S", float(FIRST_TURN))

    def start(*arrivals: tuple[float, dict]) -> tuple[bridge.Session, Script]:
        script = Script(*arrivals)
        clock = SimpleNamespace(monotonic=script.monotonic, time=script.monotonic)
        monkeypatch.setattr(bridge, "time", clock)
        session = bridge.Session("/repo", "acp")
        session.cloud_id, session.events = "session_tool", script
        return session, script

    return start


def _until_stalled(session, script: Script) -> tuple[float, str]:
    """Drain the session until it is given up; the second that happened, and the error."""
    with pytest.raises(bridge.SessionStalled) as caught:
        for _ in session.events_while_alive():
            pass
    return script.now, str(caught.value)


def test_a_long_tool_call_outlives_the_stall_limit(play) -> None:
    session, script = play((0, _use("t1")), (2000, _result("t1")), (2001, _END))
    seen = []
    for event in session.events_while_alive():
        seen += [event["payload"]["type"]] if event else []
        if seen[-1:] == ["result"]:
            break
    assert seen == ["assistant", "user", "result"] and script.now == 2001


def test_a_wedged_tool_call_is_given_up_and_named(play) -> None:
    session, script = play((10, _use("t1")))
    at, error = _until_stalled(session, script)
    assert at - 10 == pytest.approx(TOOL_STALL, abs=2)
    assert "made no progress for 5400s with open tool call(s) Bash (t1)" in error
    assert "session_tool" in error


def test_silence_after_the_result_has_the_normal_limit(play) -> None:
    session, script = play((0, _use("t1")), (2000, _result("t1")))
    at, error = _until_stalled(session, script)
    assert at - 2000 == pytest.approx(STALL, abs=2)
    assert "made no progress for 1800s;" in error and "tool call" not in error


def test_silence_without_a_tool_call_has_the_normal_limit(play) -> None:
    session, script = play((0, _TEXT))
    at, error = _until_stalled(session, script)
    assert at == pytest.approx(STALL, abs=2) and "tool call" not in error


@pytest.mark.parametrize("same_message", [True, False])
def test_the_longer_limit_holds_until_the_last_of_overlapping_calls_ends(
    play, same_message: bool
) -> None:
    calls = [(0, _use("t1", "t2"))] if same_message else [(0, _use("t1")), (5, _use("t2"))]
    session, script = play(*calls, (100, _result("t1")))
    at, error = _until_stalled(session, script)
    assert at - 100 == pytest.approx(TOOL_STALL, abs=2)
    assert "Bash (t2)" in error and "t1" not in error

    session, script = play(*calls, (100, _result("t2")), (200, _result("t1")))
    at, _ = _until_stalled(session, script)
    assert at - 200 == pytest.approx(STALL, abs=2)


def test_the_first_turn_keeps_its_own_limit(play) -> None:
    session, script = play((0, {"type": "env_manager_log", "data": {"content": "npm ci"}}))
    session.created_here = True
    session.open_tools["stale"] = "Bash"  # nothing before the first output lengthens it
    at, error = _until_stalled(session, script)
    assert at == pytest.approx(FIRST_TURN, abs=2)
    assert "after its first prompt" in error


def test_a_tool_call_in_the_first_turn_gets_the_longer_limit(play) -> None:
    session, script = play((0, _use("t1")))
    session.created_here = True
    at, _ = _until_stalled(session, script)
    assert at == pytest.approx(TOOL_STALL, abs=2)


def test_the_end_of_a_turn_closes_what_it_left_open(play) -> None:
    session, script = play((0, _use("t1")), (10, _END))
    at, _ = _until_stalled(session, script)
    assert at - 10 == pytest.approx(STALL, abs=2)


def test_a_sub_agents_events_leave_the_call_that_started_it_open(play) -> None:
    """Its calls and its result are its own; one it never finished holds nothing open."""
    helper = [
        (10, _use("inner", parent="agent")),
        (20, {**_END, "parent_tool_use_id": "agent"}),
    ]
    session, script = play((0, _use("agent")), *helper)
    at, error = _until_stalled(session, script)
    assert at - 20 == pytest.approx(TOOL_STALL, abs=2) and "inner" not in error

    session, script = play((0, _use("agent")), *helper, (30, _result("agent")))
    at, _ = _until_stalled(session, script)
    assert at - 30 == pytest.approx(STALL, abs=2)


def test_a_stopped_turn_waits_for_no_tool(play, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bridge, "interrupt", lambda _cloud_id: None)
    monkeypatch.setattr(bridge, "log", lambda _text: None)
    # The second call was already on its way when the stop went out.
    session, script = play((0, _use("t1")), (50, _use("t2")))
    session.running = True
    events = session.events_while_alive()
    next(events)
    assert session.waits_on_tool()

    session.cancel()

    assert session.interrupted and not session.waits_on_tool()
    with pytest.raises(bridge.SessionStalled, match="for 1800s;"):
        list(events)
    assert script.now - 50 == pytest.approx(STALL, abs=2)


def test_a_restarted_sandbox_took_its_tool_calls_with_it(
    play, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bridge, "send", lambda _message: None)
    monkeypatch.setattr(bridge, "log", lambda _text: None)
    handoff = {"type": "system", "subtype": "turn_handoff_available"}
    session, _ = play((0, _use("t1")), (5, handoff))
    session.usage.loaded = True

    assert bridge._mirror("acp", session, 0) == "cut off"
    assert session.open_tools == {}


def test_a_dropped_start_leaves_no_open_call_behind(play) -> None:
    session, _ = play()
    session.open_tools["t1"] = "Bash"
    session.reset_unstarted()
    assert session.open_tools == {}


def test_waiting_on_a_tool_ends_when_the_stream_was_silent_too_long(play) -> None:
    """Else a stream that never comes back would hold Omnigent's turn open for good."""
    session, script = play((0, _TEXT), (900, _use("t1")))
    events = session.events_while_alive()
    next(events)
    assert not session.waits_on_tool()
    while next(events) is None:
        pass
    script.now = 900 + TOOL_STALL
    assert session.waits_on_tool()
    script.now += 1
    assert not session.waits_on_tool()


def test_only_a_keepalive_sent_while_a_tool_runs_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[dict] = []
    beat_done = threading.Event()

    def update(_acp_id: str, upd: dict) -> None:
        sent.append(upd)
        if len(sent) == 1:
            session.note_tools(_use("t1"))
        elif len(sent) == 2:
            session.note_tools(_result("t1"))
        else:
            beat_done.set()

    monkeypatch.setattr(bridge, "update", update)
    monkeypatch.setattr(bridge, "KEEPALIVE_S", 0)
    session = bridge.Session("/repo", "acp-beat")
    monkeypatch.setitem(bridge.SESSIONS, "acp-beat", session)
    bridge.keepalive("acp-beat", beat_done)

    assert [upd.get("_meta") for upd in sent] == [None, {bridge.TOOL_WAIT_META: True}, None]
    assert all(upd["content"]["text"] == "" for upd in sent)


@pytest.mark.parametrize(
    ("stall", "tool_stall", "limit"),
    [(None, None, 5400), (None, "7200", 7200), (None, "60", 1800), ("9000", None, 9000)],
)
def test_the_tool_limit_is_configurable_and_never_below_the_stall_limit(
    monkeypatch: pytest.MonkeyPatch, stall: str | None, tool_stall: str | None, limit: float
) -> None:
    for name, value in (
        ("CLAUDE_CLOUD_STALL_TIMEOUT_S", stall),
        ("OMNIGENT_CLOUD_TOOL_STALL_TIMEOUT_S", tool_stall),
    ):
        monkeypatch.delenv(name, raising=False)
        if value is not None:
            monkeypatch.setenv(name, value)
    assert limit == _load("claude_cloud_acp_tool_limit").TOOL_STALL_TIMEOUT_S
