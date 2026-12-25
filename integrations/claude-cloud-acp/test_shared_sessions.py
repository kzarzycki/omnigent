"""Several Omnigent sessions on one bridge: what happens to one never reaches another."""

from __future__ import annotations

import importlib.util
import io
import json
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "claude_cloud_acp_shared", Path(__file__).with_name("claude_cloud_acp.py")
)
bridge = importlib.util.module_from_spec(_spec)
sys.modules["claude_cloud_acp_shared"] = bridge
_spec.loader.exec_module(bridge)


_REAL_SEND = bridge._send  # the fixture replaces it


class Cloud:
    def __init__(self) -> None:
        self.sent: list[dict] = []  # to Omnigent
        self.posted: list[tuple[str, dict]] = []  # to the cloud sessions
        self.interrupted: list[str] = []
        self.archived: list[str] = []

    def send(self, message: dict) -> None:
        self.sent.append(message)
        if acp_id := (message.get("params") or {}).get("sessionId"):
            bridge._last_sent[acp_id] = time.monotonic()  # or its keepalive never rests


@pytest.fixture
def cloud(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Cloud]:
    fake = Cloud()
    monkeypatch.setattr(bridge, "STATE_FILE", tmp_path / "state" / "sessions.json")
    monkeypatch.setattr(bridge, "send", fake.send)
    bridge._last_sent.clear()
    monkeypatch.setattr(bridge, "interrupt", fake.interrupted.append)
    monkeypatch.setattr(bridge, "archive", fake.archived.append)
    monkeypatch.setattr(bridge, "respond", lambda s, _r, body: fake.posted.append((s, body)))
    monkeypatch.setattr(bridge, "_send", lambda *_: (0, False))
    bridge.SESSIONS.clear()
    bridge._let_go.clear()
    yield fake
    bridge.SESSIONS.clear()


def _session(name: str) -> bridge.Session:
    session = bridge.SESSIONS[name] = bridge.Session("/repo", name)
    session.cloud_id = f"cse_{name}"
    session.caught_up = session.marked = session.usage.loaded = True
    session.reader = threading.current_thread()  # no network stream
    return session


def _until(done: Callable[[], object]) -> None:
    deadline = time.monotonic() + 10
    while not done():
        assert time.monotonic() < deadline
        time.sleep(0.01)


def _prompt(name: str) -> threading.Thread:
    msg = {"id": name, "params": {"sessionId": name, "prompt": [{"type": "text", "text": "go"}]}}
    turn = threading.Thread(target=bridge.handle_prompt, args=(msg,), daemon=True)
    turn.start()
    _until(lambda: bridge.SESSIONS[name].running)
    return turn


def _event(number: int, **payload: object) -> dict:
    return {"sequence_num": str(number), "payload": payload}


@pytest.mark.usefixtures("cloud")
def test_one_sessions_result_does_not_end_anothers_sub_agent() -> None:
    a, b = _session("a"), _session("b")
    call = {"type": "tool_use", "id": "helper", "name": "Agent", "input": {"prompt": "look"}}
    bridge.to_updates({"type": "assistant", "message": {"content": [call]}}, a.open_subagents)

    assert bridge.to_updates({"type": "result"}, b.open_subagents) == ([], True)

    (end,), done = bridge.to_updates({"type": "result"}, a.open_subagents)
    assert done and end["toolCallId"] == "helper"


def test_a_mirrored_turn_keeps_its_sub_agents_to_its_session(cloud: Cloud) -> None:
    a, b = _session("a"), _session("b")
    turns = {"a": _prompt("a"), "b": _prompt("b")}
    call = {"type": "tool_use", "id": "helper", "name": "Agent", "input": {"prompt": "look"}}
    a.events.put(_event(1, type="assistant", message={"content": [call]}))
    _until(lambda: a.open_subagents)

    for name, session in (("b", b), ("a", a)):
        session.events.put(_event(2, type="result"))
        turns[name].join(10)

    ends = [m["params"]["sessionId"] for m in cloud.sent if '"event": "end"' in json.dumps(m)]
    assert ends == ["a"]


def test_a_busy_session_does_not_silence_a_quiet_ones_keepalive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(bridge, "KEEPALIVE_S", 0.2)
    bridge._last_sent.clear()
    bridge.update("quiet", {})
    done = threading.Event()
    beat = threading.Thread(target=bridge.keepalive, args=("quiet", done), daemon=True)
    beat.start()
    for _ in range(12):
        bridge.update("busy", {})
        time.sleep(0.05)
    done.set()
    beat.join()

    about = [json.loads(line)["params"]["sessionId"] for line in out.getvalue().splitlines()]
    assert about.count("quiet") in (3, 4)  # the first one, then one each 0.2 s


def test_session_ended_archives_the_session_it_names(cloud: Cloud) -> None:
    for name in ("a", "b", "c"):
        _session(name)

    bridge.answer_session_ended(1, {"sessionId": "a"})
    assert cloud.archived == ["cse_a"]
    bridge.answer_session_ended(2, {"sessionId": "gone", "cloudSessionId": "cse_b"})
    assert cloud.archived == ["cse_a", "cse_b"]
    assert bridge.SESSIONS["b"].archived

    bridge.answer_session_ended(3)  # none named: all that are left, as when it holds just one
    assert cloud.archived == ["cse_a", "cse_b", "cse_c"]


def test_a_detached_turn_stops_here_and_is_not_recorded_as_seen(cloud: Cloud) -> None:
    a, b = _session("a"), _session("b")
    turns = [_prompt("a"), _prompt("b")]
    a.events.put(_event(1, type="assistant", message={"content": []}))

    bridge.detach_session("a")
    turns[0].join(10)

    assert not turns[0].is_alive() and not a.running and b.running
    assert "a" not in bridge.SESSIONS and cloud.interrupted == []
    b.events.put(_event(2, type="result"))
    turns[1].join(10)
    answers = {m["id"]: m for m in cloud.sent if "id" in m}
    assert list(answers) == ["b"] and answers["b"]["result"]["stopReason"] == "end_turn"
    known = bridge.recall()
    assert known.get("seen:cse_b") == "2" and "seen:cse_a" not in known


def test_a_session_detached_before_its_prompt_went_out_sends_nothing(
    cloud: Cloud, monkeypatch: pytest.MonkeyPatch
) -> None:
    reached: list[str] = []
    monkeypatch.setattr(
        bridge, "create_cloud_session", lambda *_a, **_k: reached.append("create") or "cse_new"
    )
    monkeypatch.setattr(bridge, "send_message", lambda *_: reached.append("send") or (0, False))
    monkeypatch.setattr(bridge, "_send", _REAL_SEND)
    for name in ("fresh", "going"):
        session = _session(name)
        session.detached.set()
        if name == "fresh":
            session.cloud_id = None
        with pytest.raises(bridge.SessionDetached):
            bridge.run_turn(name, "go")

    assert reached == [] and cloud.interrupted == []


@pytest.mark.usefixtures("cloud")
def test_a_detached_sessions_stream_is_no_longer_read(monkeypatch: pytest.MonkeyPatch) -> None:
    keepalives = iter(lambda: time.sleep(0.01), "never")
    monkeypatch.setattr(bridge, "stream_events", lambda *_: keepalives)
    session = _session("a")
    session.reader = None
    session.follow(0)
    assert session.reader.is_alive()

    bridge.detach_session("a")

    session.reader.join(10)
    assert not session.reader.is_alive()


def test_a_cancel_still_on_its_way_is_delivered_for_a_detached_session(cloud: Cloud) -> None:
    a = _session("a")
    _session("b").running = True
    a.running = True
    a.cancelled.set()

    bridge.detach_session("a")

    _until(lambda: cloud.interrupted)
    assert cloud.interrupted == ["cse_a"]


def test_requests_open_at_a_detach_stay_unanswered(cloud: Cloud) -> None:
    a, b = _session("a"), _session("b")
    asks = {
        name: {
            "type": "control_request",
            "request_id": f"ask-{name}",
            "request": {"subtype": "can_use_tool", "tool_name": "Bash", "input": {}},
        }
        for name in ("a", "b")
    }
    answering = [
        threading.Thread(target=s.answer, args=(asks[s.acp_id],), daemon=True) for s in (a, b)
    ]
    for thread in answering:
        thread.start()
    _until(lambda: len(cloud.sent) == 2)

    bridge.detach_session("a")
    answering[0].join(10)
    assert not answering[0].is_alive() and answering[1].is_alive()

    asked = next(m for m in cloud.sent if m["params"]["sessionId"] == "b")
    allow = {"result": {"outcome": {"outcome": "selected", "optionId": "allow"}}}
    bridge._replies[asked["id"]].put({"id": asked["id"], **allow})
    answering[1].join(10)
    assert [(s, d["behavior"]) for s, d in cloud.posted] == [("cse_b", "allow")]

    a.answer(asks["a"])  # one the stream still brings goes unanswered too
    assert len(cloud.sent) == 2 and len(cloud.posted) == 1


def test_a_tool_result_that_comes_after_the_detach_is_kept_for_the_next_session(
    cloud: Cloud,
) -> None:
    a = _session("a")
    calls: list[dict] = []

    def call(message: dict) -> dict:
        calls.append(message)
        bridge.detach_session("a")
        return {"jsonrpc": "2.0", "id": 1, "result": {"done": True}}

    a.mcp["omnigent"] = proxy = bridge.McpProxy({"name": "omnigent", "command": "unused"})
    proxy.handle = call
    request = {
        "request_id": "call-1",
        "request": {
            "subtype": "mcp_message",
            "server_name": "omnigent",
            "message": {"id": 1, "method": "tools/call", "params": {"name": "x"}},
        },
    }
    a.answer(request)
    assert cloud.posted == []

    successor = _session("a2")
    successor.mcp = {"omnigent": proxy}
    successor.answer(request)
    ((_, answer),) = cloud.posted
    assert answer["mcp_response"]["result"] == {"done": True} and len(calls) == 1


@pytest.mark.usefixtures("cloud")
def test_a_detach_ends_only_that_sessions_tool_servers() -> None:
    servers = {}
    for name in ("a", "b"):
        spec = {"name": "echo", "command": sys.executable, "args": ["-c", bridge.ECHO_MCP]}
        _session(name).mcp = {"echo": bridge.McpProxy(spec)}
        servers[name] = bridge.SESSIONS[name].mcp["echo"]
        servers[name].handle({"jsonrpc": "2.0", "id": 0, "method": "initialize"})
    try:
        bridge.detach_session("a")
        _until(lambda: servers["a"].proc.poll() is not None)
        assert servers["b"].proc.poll() is None
        with pytest.raises(bridge.SessionDetached):
            servers["a"].handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert servers["a"].proc.poll() is not None
    finally:
        servers["b"].proc.kill()


# An MCP server that notes each call in a file and answers only calls to "quick".
_STUCK_MCP = """
import json, pathlib, sys
for line in sys.stdin:
    message = json.loads(line)
    name = (message.get("params") or {}).get("name")
    if name:
        with pathlib.Path(sys.argv[1]).open("a") as calls:
            calls.write(name + "\\n")
    if "id" in message and name != "stuck":
        print(json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": {}}), flush=True)
"""


def test_calls_a_detach_cuts_short_are_told_apart_from_calls_that_never_ran(
    cloud: Cloud, tmp_path: Path
) -> None:
    calls = tmp_path / "calls"
    spec = {"name": "tools", "command": sys.executable, "args": ["-c", _STUCK_MCP, str(calls)]}

    def request(name: str) -> dict:
        message = {"jsonrpc": "2.0", "id": name, "method": "tools/call", "params": {"name": name}}
        asked = {"subtype": "mcp_message", "server_name": "tools", "message": message}
        return {"request_id": f"call-{name}", "request": asked}

    a = _session("a")
    a.mcp = {"tools": bridge.McpProxy(spec)}
    answering = []
    for name in ("stuck", "quick"):  # the second waits for the first
        thread = threading.Thread(target=a.answer, args=(request(name),), daemon=True)
        thread.start()
        answering.append(thread)
        _until(bridge._answer_file(f"call-{name}").exists)
        _until(lambda: calls.exists() and calls.read_text())
    bridge.detach_session("a")
    for thread in answering:
        thread.join(10)
        assert not thread.is_alive()
    assert cloud.posted == [] and calls.read_text().split() == ["stuck"]

    successor = _session("a2")
    successor.mcp = {"tools": bridge.McpProxy(spec)}
    try:
        successor.answer(request("stuck"))
        successor.answer(request("quick"))
        stuck, quick = (body["mcp_response"] for _, body in cloud.posted)
        assert "may have taken effect" in stuck["error"]["message"]
        assert "result" in quick and calls.read_text().split() == ["stuck", "quick"]
    finally:
        successor.mcp["tools"].proc.kill()


def _tool_call(name: str) -> dict:
    message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name}}
    asked = {"subtype": "mcp_message", "server_name": "tools", "message": message}
    return {"request_id": f"call-{name}", "request": asked}


def test_a_call_whose_server_was_still_starting_at_the_detach_never_ran(cloud: Cloud) -> None:
    silent = {"name": "tools", "command": sys.executable, "args": ["-c", "input(); input()"]}
    a = _session("a")
    a.mcp = {"tools": bridge.McpProxy(silent)}
    answering = threading.Thread(target=a.answer, args=(_tool_call("send"),), daemon=True)
    answering.start()
    _until(lambda: a.mcp["tools"].proc is not None)
    bridge.detach_session("a")
    answering.join(10)
    assert not answering.is_alive() and cloud.posted == []
    assert not bridge._answer_file("call-send").exists()  # so the next session runs it


@pytest.mark.usefixtures("cloud")
def test_a_queued_call_is_not_written_to_a_server_that_is_being_ended() -> None:
    proxy = bridge.McpProxy({"name": "echo", "command": sys.executable, "args": []})
    proxy.proc = subprocess.Popen(["sleep", "30"], stdin=subprocess.PIPE)  # not dead yet
    proxy.closed = True
    try:
        with pytest.raises(bridge.SessionDetached):
            proxy.handle(_tool_call("send")["request"]["message"])
    finally:
        proxy.proc.kill()
        proxy.proc.wait()


def test_a_bridge_that_leaves_as_a_whole_still_answers_its_open_calls(
    cloud: Cloud, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bridge, "_shutting_down", threading.Event())
    spec = {"name": "echo", "command": sys.executable, "args": ["-c", bridge.ECHO_MCP]}
    a = _session("a")
    a.mcp = {"tools": bridge.McpProxy(spec)}
    a.answer(_tool_call("echo"))
    bridge.end_children()
    a.answer(_tool_call("send"))
    assert "shutting down" in cloud.posted[-1][1]["mcp_response"]["error"]["message"]


def test_a_prompt_read_just_before_the_detach_does_not_bring_the_session_back(
    cloud: Cloud, monkeypatch: pytest.MonkeyPatch
) -> None:
    posted: list[str] = []
    monkeypatch.setattr(bridge, "_send", lambda _s, text: posted.append(text) or (0, False))
    monkeypatch.setattr(bridge, "fetch_events", lambda *_: ([], None))
    _session("a")
    bridge.remember("a", "cse_a")
    bridge.detach_session("a")
    prompt = [{"type": "text", "text": "go"}]
    bridge.handle_prompt({"id": 1, "params": {"sessionId": "a", "prompt": prompt}})
    assert posted == [] and cloud.sent == [] and "a" not in bridge.SESSIONS

    # Its Omnigent session may still end, which archives the cloud session it held.
    bridge.answer_session_ended(2, {"sessionId": "a"})
    assert cloud.archived == ["cse_a"]


def test_a_slow_interrupt_does_not_hold_up_other_sessions(
    cloud: Cloud, monkeypatch: pytest.MonkeyPatch
) -> None:
    released, delivered = threading.Event(), []

    def interrupt(cloud_id: str) -> None:
        released.wait(10)
        delivered.append(cloud_id)

    monkeypatch.setattr(bridge, "interrupt", interrupt)
    _session("a").running = True
    _session("b")
    lines = [
        {"method": "session/cancel", "params": {"sessionId": "a"}},
        {"id": 5, "method": "session/set_model", "params": {"sessionId": "b", "modelId": "opus"}},
        {"method": bridge.SESSION_DETACHED_METHOD, "params": {"sessionId": "b"}},
    ]
    monkeypatch.setattr(sys, "stdin", io.StringIO("".join(json.dumps(m) + "\n" for m in lines)))

    bridge.read_requests()  # returns at EOF, with the interrupt still under way

    assert delivered == [] and cloud.sent == [{"jsonrpc": "2.0", "id": 5, "result": {}}]
    assert list(bridge.SESSIONS) == ["a"] and bridge.SESSIONS["a"].cancelled.is_set()
    released.set()
    _until(lambda: delivered == ["cse_a"])
