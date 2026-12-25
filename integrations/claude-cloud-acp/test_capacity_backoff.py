"""Remote concurrency and rate-limit refusals fail fast and retry with bounded jittered backoff."""

import contextlib
import importlib.util
import io
import sys
import threading
import time
import urllib.error
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "claude_cloud_acp", Path(__file__).with_name("claude_cloud_acp.py")
)
bridge = importlib.util.module_from_spec(_spec)
sys.modules["claude_cloud_acp"] = bridge
_spec.loader.exec_module(bridge)

BRIEF = "run the task"
TOO_MANY = "Too many tasks at once. Try again in a few minutes."
ASSISTANT_OK = {
    "type": "assistant",
    "message": {"content": [{"type": "text", "text": "done"}]},
}
RESULT_OK = {"type": "result", "subtype": "success", "is_error": False}


def _http_error(
    code: int,
    body: bytes = b"",
    reason: str = "Too Many Requests",
    headers: dict[str, str] | None = None,
) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        "https://api.example.invalid/v1/code/sessions",
        code,
        reason,
        headers or {},
        io.BytesIO(body),
    )


def _stream_from(items: list[dict | Exception]):
    """Yield *items* as numbered cloud events (or exceptions), then hold the stream quiet."""
    seq = 0
    for item in items:
        if isinstance(item, Exception):
            yield item
        else:
            seq += 1
            yield {"sequence_num": str(seq), "payload": item}
    while True:
        time.sleep(0.05)
        yield None


@pytest.fixture
def env(monkeypatch, tmp_path):
    """Isolated bridge state with recorded ACP messages, sessions, API calls, and sleeps."""
    sent: list[dict] = []
    sleeps: list[float] = []
    created: list[str] = []
    api_calls: list[str] = []

    def fake_send(message: dict) -> None:
        sent.append(message)
        about = message.get("params") or message.get("result") or {}
        if acp_id := about.get("sessionId"):
            bridge._last_sent[acp_id] = time.monotonic()

    monkeypatch.setattr(bridge, "STATE_FILE", tmp_path / "state" / "sessions.json")
    monkeypatch.setattr(bridge, "send", fake_send)
    monkeypatch.setattr(bridge, "call_api", lambda path, *_a, **_k: api_calls.append(path) or {})
    monkeypatch.setattr(bridge, "_sleep_retry", lambda _s, delay: sleeps.append(delay))
    monkeypatch.setattr(bridge, "FIRST_TURN_TIMEOUT_S", 600.0)
    monkeypatch.setattr(bridge, "STALL_TIMEOUT_S", 1800.0)
    monkeypatch.setattr(bridge, "CAPACITY_RETRY_MAX_ATTEMPTS", 3)
    monkeypatch.setattr(bridge, "CAPACITY_RETRY_BASE_S", 10.0)
    monkeypatch.setattr(bridge, "CAPACITY_RETRY_MAX_S", 45.0)
    monkeypatch.setattr(bridge, "CAPACITY_RETRY_BUDGET_S", 90.0)
    bridge.SESSIONS.clear()
    bridge._last_sent.clear()
    try:
        yield {"sent": sent, "sleeps": sleeps, "created": created, "api_calls": api_calls}
    finally:
        readers = []
        for session in list(bridge.SESSIONS.values()):
            session.detached.set()
            if session._reader_stop is not None:
                session._reader_stop.set()
            if session.reader is not None and session.reader is not threading.current_thread():
                readers.append(session.reader)
        for reader in readers:
            reader.join(timeout=2.0)
        bridge.SESSIONS.clear()
        bridge._last_sent.clear()


def _new_session(acp_id: str = "acp-a") -> bridge.Session:
    session = bridge.SESSIONS[acp_id] = bridge.Session("/repo", acp_id)
    return session


def test_env_manager_log_too_many_tasks_fails_fast_without_600s_wait(env, monkeypatch):
    monkeypatch.setattr(bridge, "CAPACITY_RETRY_MAX_ATTEMPTS", 0)
    monkeypatch.setattr(bridge, "create_cloud_session", lambda *_, **__: "session_00000000000")
    monkeypatch.setattr(
        bridge,
        "stream_events",
        lambda _cid, _after: _stream_from(
            [{"type": "env_manager_log", "data": {"content": TOO_MANY}}]
        ),
    )
    _new_session()
    t0 = time.monotonic()
    with pytest.raises(RuntimeError) as caught:
        bridge.run_turn("acp-a", BRIEF)
    elapsed = time.monotonic() - t0
    assert elapsed < 10.0, f"waited {elapsed:.2f}s instead of failing fast"
    msg = str(caught.value)
    assert "concurrency/rate limit" in msg
    assert "Too many tasks at once" in msg
    assert "1 attempt(s)" in msg
    assert bridge.recall() == {"abandoned:session_00000000000": "1"}
    assert bridge.SESSIONS["acp-a"].cloud_id is None
    assert env["api_calls"] == ["/v1/code/sessions/session_00000000000/archive"]


def test_env_manager_log_and_error_event_retry_with_bounded_jittered_backoff_then_succeed(
    env, monkeypatch
):
    streams = [
        [{"type": "env_manager_log", "data": {"content": TOO_MANY}}],
        [
            {
                "type": "error",
                "error": {"type": "rate_limit_error", "message": "slow down"},
            }
        ],
        [ASSISTANT_OK, RESULT_OK],
    ]

    def create(*_args, **_kwargs):
        cid = f"session_0000000000{len(env['created'])}"
        env["created"].append(cid)
        return cid

    monkeypatch.setattr(bridge, "create_cloud_session", create)
    monkeypatch.setattr(
        bridge,
        "stream_events",
        lambda cid, _after: _stream_from(streams[int(cid[-1])]),
    )
    _new_session()
    assert bridge.run_turn("acp-a", BRIEF) == "end_turn"
    assert env["created"] == [
        "session_00000000000",
        "session_00000000001",
        "session_00000000002",
    ]
    assert env["api_calls"] == [
        "/v1/code/sessions/session_00000000000/archive",
        "/v1/code/sessions/session_00000000001/archive",
    ]
    assert len(env["sleeps"]) == 2
    assert 7.5 <= env["sleeps"][0] <= 12.5, env["sleeps"]
    assert 15.0 <= env["sleeps"][1] <= 25.0, env["sleeps"]
    assert sum(env["sleeps"]) <= bridge.CAPACITY_RETRY_BUDGET_S
    thoughts = [
        m["params"]["update"]["content"]["text"]
        for m in env["sent"]
        if m.get("method") == "session/update"
        and m["params"]["update"].get("sessionUpdate") == "agent_thought_chunk"
    ]
    assert any("retrying in" in t and "(1/3)" in t for t in thoughts), thoughts
    assert any("retrying in" in t and "(2/3)" in t for t in thoughts), thoughts
    recalled = bridge.recall()
    assert recalled["acp-a"] == "session_00000000002"
    assert "seen:session_00000000000" not in recalled
    assert "seen:session_00000000001" not in recalled


def test_exhausted_retries_fail_fast_with_actionable_error_and_clean_state(env, monkeypatch):
    def create(*_args, **_kwargs):
        cid = f"session_0000000000{len(env['created'])}"
        env["created"].append(cid)
        return cid

    monkeypatch.setattr(bridge, "create_cloud_session", create)
    monkeypatch.setattr(
        bridge,
        "stream_events",
        lambda _cid, _after: _stream_from(
            [{"type": "env_manager_log", "data": {"content": TOO_MANY}}]
        ),
    )
    _new_session()
    t0 = time.monotonic()
    with pytest.raises(RuntimeError) as caught:
        bridge.run_turn("acp-a", BRIEF)
    assert time.monotonic() - t0 < 10.0
    msg = str(caught.value)
    assert "4 attempt(s)" in msg
    assert "concurrency/rate limit" in msg
    assert "Too many tasks at once" in msg
    assert "Wait a few minutes" in msg
    assert len(env["created"]) == 4
    assert env["api_calls"] == [f"/v1/code/sessions/{cid}/archive" for cid in env["created"]]
    assert len(env["sleeps"]) == 3
    assert all(0 < d <= bridge.CAPACITY_RETRY_MAX_S for d in env["sleeps"]), env["sleeps"]
    assert sum(env["sleeps"]) <= bridge.CAPACITY_RETRY_BUDGET_S
    assert bridge.recall() == {f"abandoned:{cid}": "1" for cid in env["created"]}
    assert bridge.SESSIONS["acp-a"].cloud_id is None


def test_http_429_on_session_create_retries_and_honors_bounded_retry_after(env, monkeypatch):
    calls: list[str] = []

    def api(path, _body=None, _method=None):
        calls.append(path)
        if len(calls) == 1:
            raise _http_error(
                429,
                body=f'{{"error": {{"message": "{TOO_MANY}"}}}}'.encode(),
                headers={"Retry-After": "18"},
            )
        if len(calls) == 2:
            raise _http_error(
                429,
                body=b'{"error": {"message": "Too many tasks at once"}}',
                headers={"Retry-After": "600"},
            )
        return {"id": "session_00000000002"}

    monkeypatch.setattr(bridge, "call_api", api)
    monkeypatch.setattr(
        bridge,
        "resolve_source",
        lambda _cwd, _src=None: {"remote_url": "https://github.com/o/r"},
    )
    monkeypatch.setattr(
        bridge,
        "stream_events",
        lambda _cid, _after: _stream_from([ASSISTANT_OK, RESULT_OK]),
    )
    _new_session()
    assert bridge.run_turn("acp-a", BRIEF) == "end_turn"
    assert calls == ["/v1/code/sessions", "/v1/code/sessions", "/v1/code/sessions"]
    assert len(env["sleeps"]) == 2
    assert 18.0 <= env["sleeps"][0] <= bridge.CAPACITY_RETRY_MAX_S
    assert env["sleeps"][1] == bridge.CAPACITY_RETRY_MAX_S


def test_http_429_on_event_stream_does_not_abandon_live_session(env, monkeypatch):
    def create(*_args, **_kwargs):
        cid = f"session_0000000000{len(env['created'])}"
        env["created"].append(cid)
        return cid

    def stream(_cid, _after):
        yield {
            "sequence_num": "1",
            "payload": {"type": "env_manager_log", "data": {"content": "cloning repo"}},
        }
        yield _http_error(429, b'{"error": {"message": "Too many requests"}}')
        time.sleep(0.05)
        yield {"sequence_num": "2", "payload": ASSISTANT_OK}
        yield {"sequence_num": "3", "payload": RESULT_OK}
        while True:
            time.sleep(0.05)
            yield None

    monkeypatch.setattr(bridge, "create_cloud_session", create)
    monkeypatch.setattr(bridge, "stream_events", stream)
    _new_session()
    assert bridge.run_turn("acp-a", BRIEF) == "end_turn"
    assert env["created"] == ["session_00000000000"]
    assert env["sleeps"] == []
    assert env["api_calls"] == []


def test_benign_setup_logs_mentioning_rate_limit_do_not_abandon_session(env, monkeypatch):
    def create(*_args, **_kwargs):
        cid = f"session_0000000000{len(env['created'])}"
        env["created"].append(cid)
        return cid

    benign_events = [
        {
            "type": "env_manager_log",
            "data": {"content": "npm notice: the registry rate limit is 5000 requests/hour"},
        },
        {
            "type": "env_manager_log",
            "data": {"content": "pip WARNING: HTTP 429 Too Many Requests from package mirror"},
        },
        {
            "type": "system",
            "content": "API rate limit status: 4999 remaining",
        },
        ASSISTANT_OK,
        RESULT_OK,
    ]
    monkeypatch.setattr(bridge, "create_cloud_session", create)
    monkeypatch.setattr(bridge, "stream_events", lambda _cid, _after: _stream_from(benign_events))
    _new_session()
    assert bridge.run_turn("acp-a", BRIEF) == "end_turn"
    assert env["created"] == ["session_00000000000"]
    assert env["sleeps"] == []
    assert env["api_calls"] == []


def test_unstarted_result_error_retries_for_capacity_but_not_setup_failure(env, monkeypatch):
    def create(*_args, **_kwargs):
        cid = f"session_0000000000{len(env['created'])}"
        env["created"].append(cid)
        return cid

    def stream_capacity(cid, _after):
        if cid.endswith("0"):
            return _stream_from([{"type": "result", "is_error": True, "errors": [TOO_MANY]}])
        return _stream_from([ASSISTANT_OK, RESULT_OK])

    monkeypatch.setattr(bridge, "create_cloud_session", create)
    monkeypatch.setattr(bridge, "stream_events", stream_capacity)
    _new_session("acp-cap")
    assert bridge.run_turn("acp-cap", BRIEF) == "end_turn"
    assert len(env["sleeps"]) == 1
    assert env["api_calls"] == ["/v1/code/sessions/session_00000000000/archive"]

    env["created"].clear()
    env["sleeps"].clear()
    env["api_calls"].clear()
    monkeypatch.setattr(
        bridge,
        "stream_events",
        lambda _cid, _after: _stream_from(
            [{"type": "result", "is_error": True, "errors": ["Setup script failed."]}]
        ),
    )
    _new_session("acp-setup")
    with pytest.raises(RuntimeError, match="setup failed: Setup script failed"):
        bridge.run_turn("acp-setup", BRIEF)
    assert len(env["created"]) == 1
    assert env["sleeps"] == []


def test_retry_budget_caps_total_wait_and_stops_early(env, monkeypatch):
    now = [100.0]

    def fake_monotonic():
        return now[0]

    def fake_sleep(_s, delay):
        env["sleeps"].append(delay)
        now[0] += delay

    monkeypatch.setattr(bridge.time, "monotonic", fake_monotonic)
    monkeypatch.setattr(bridge, "_sleep_retry", fake_sleep)
    monkeypatch.setattr(bridge, "CAPACITY_RETRY_MAX_ATTEMPTS", 5)
    monkeypatch.setattr(bridge, "CAPACITY_RETRY_BASE_S", 20.0)
    monkeypatch.setattr(bridge, "CAPACITY_RETRY_MAX_S", 30.0)
    monkeypatch.setattr(bridge, "CAPACITY_RETRY_BUDGET_S", 40.0)
    monkeypatch.setattr(bridge, "create_cloud_session", lambda *_, **__: "session_00000000000")
    monkeypatch.setattr(
        bridge,
        "stream_events",
        lambda _cid, _after: _stream_from(
            [{"type": "env_manager_log", "data": {"content": TOO_MANY}}]
        ),
    )
    _new_session()
    with pytest.raises(RuntimeError, match="concurrency/rate limit"):
        bridge.run_turn("acp-a", BRIEF)
    assert sum(env["sleeps"]) <= 40.0 + 1e-6
    assert len(env["sleeps"]) < 5


def test_late_first_refusal_still_gets_retry_budget(env, monkeypatch):
    now = [100.0]
    monkeypatch.setattr(bridge.time, "monotonic", lambda: now[0])

    def create(*_args, **_kwargs):
        cid = f"session_0000000000{len(env['created'])}"
        env["created"].append(cid)
        return cid

    def slow_stream(cid, _after):
        if cid.endswith("0"):
            now[0] += 95.0  # refusal arrives 95s after _create_and_mirror started
            return _stream_from([{"type": "env_manager_log", "data": {"content": TOO_MANY}}])
        return _stream_from([ASSISTANT_OK, RESULT_OK])

    monkeypatch.setattr(bridge, "create_cloud_session", create)
    monkeypatch.setattr(bridge, "stream_events", slow_stream)
    _new_session()
    assert bridge.run_turn("acp-a", BRIEF) == "end_turn"
    assert len(env["created"]) == 2
    assert len(env["sleeps"]) == 1


def test_assistant_message_quoting_too_many_tasks_is_not_treated_as_refusal(env, monkeypatch):
    monkeypatch.setattr(bridge, "create_cloud_session", lambda *_, **__: "session_00000000000")
    quoted = {
        "type": "assistant",
        "message": {"content": [{"type": "text", "text": f"Handling: {TOO_MANY}"}]},
    }
    monkeypatch.setattr(
        bridge,
        "stream_events",
        lambda _cid, _after: _stream_from([quoted, RESULT_OK]),
    )
    _new_session()
    assert bridge.run_turn("acp-a", BRIEF) == "end_turn"
    assert env["sleeps"] == []


def test_cancel_during_retry_backoff_returns_cancelled_and_leaves_no_marker(env, monkeypatch):
    def create(*_args, **_kwargs):
        cid = f"session_0000000000{len(env['created'])}"
        env["created"].append(cid)
        return cid

    def cancel_during_sleep(session, delay):
        env["sleeps"].append(delay)
        session.cancelled.set()

    monkeypatch.setattr(bridge, "create_cloud_session", create)
    monkeypatch.setattr(bridge, "_sleep_retry", cancel_during_sleep)
    monkeypatch.setattr(
        bridge,
        "stream_events",
        lambda _cid, _after: _stream_from(
            [{"type": "env_manager_log", "data": {"content": TOO_MANY}}]
        ),
    )
    _new_session()
    assert bridge.run_turn("acp-a", BRIEF) == "cancelled"
    assert len(env["created"]) == 1
    assert len(env["sleeps"]) == 1
    assert env["api_calls"] == ["/v1/code/sessions/session_00000000000/archive"]
    transcript = "".join(
        m["params"]["update"]["content"]["text"]
        for m in env["sent"]
        if m.get("method") == "session/update"
        and m["params"]["update"].get("sessionUpdate") == "agent_message_chunk"
    )
    assert bridge.split_replay(transcript, "/repo")[0] is None


def test_cancel_already_set_before_delay_skips_sleep(env, monkeypatch):
    def create(*_args, **_kwargs):
        cid = f"session_0000000000{len(env['created'])}"
        env["created"].append(cid)
        bridge.SESSIONS["acp-a"].cancelled.set()
        return cid

    monkeypatch.setattr(bridge, "create_cloud_session", create)
    monkeypatch.setattr(
        bridge,
        "stream_events",
        lambda _cid, _after: _stream_from(
            [{"type": "env_manager_log", "data": {"content": TOO_MANY}}]
        ),
    )
    _new_session()
    assert bridge.run_turn("acp-a", BRIEF) == "cancelled"
    assert env["sleeps"] == []


def test_archive_failure_does_not_block_capacity_retry(env, monkeypatch):
    streams = [
        [{"type": "env_manager_log", "data": {"content": TOO_MANY}}],
        [ASSISTANT_OK, RESULT_OK],
    ]

    def create(*_args, **_kwargs):
        cid = f"session_0000000000{len(env['created'])}"
        env["created"].append(cid)
        return cid

    def failing_api(path, *_args, **_kwargs):
        env["api_calls"].append(path)
        raise _http_error(500, b'{"error": {"message": "archive failed"}}', reason="Server Error")

    monkeypatch.setattr(bridge, "create_cloud_session", create)
    monkeypatch.setattr(bridge, "call_api", failing_api)
    monkeypatch.setattr(
        bridge,
        "stream_events",
        lambda cid, _after: _stream_from(streams[int(cid[-1])]),
    )
    _new_session()
    assert bridge.run_turn("acp-a", BRIEF) == "end_turn"
    assert env["created"] == ["session_00000000000", "session_00000000001"]
    assert env["api_calls"] == ["/v1/code/sessions/session_00000000000/archive"]


def test_legacy_sessions_endpoint_429_retries_as_capacity_refusal(env, monkeypatch):
    calls: list[str] = []

    def api(path, _body=None, _method=None):
        calls.append(path)
        if path == "/v1/code/sessions":
            raise _http_error(404, b'{"error": {"message": "not found"}}', reason="Not Found")
        if len(calls) == 2:
            raise _http_error(429, b"", reason="Limit")
        return {"id": "session_00000000001"}

    monkeypatch.setattr(bridge, "call_api", api)
    monkeypatch.setattr(
        bridge,
        "resolve_source",
        lambda _cwd, _src=None: {"remote_url": "https://github.com/o/r"},
    )
    monkeypatch.setattr(
        bridge,
        "stream_events",
        lambda _cid, _after: _stream_from([ASSISTANT_OK, RESULT_OK]),
    )
    _new_session()
    assert bridge.run_turn("acp-a", BRIEF) == "end_turn"
    assert calls == [
        "/v1/code/sessions",
        "/v1/sessions",
        "/v1/code/sessions",
        "/v1/sessions",
    ]
    assert len(env["sleeps"]) == 1


@pytest.mark.usefixtures("env")
def test_reset_unstarted_stops_old_reader_thread(monkeypatch):
    session = _new_session()
    session.cloud_id = "session_00000000000"
    monkeypatch.setattr(bridge, "stream_events", lambda _cid, _after: _stream_from([]))
    session.follow(0)
    old_reader = session.reader
    assert old_reader is not None and old_reader.is_alive()
    session.reset_unstarted()
    old_reader.join(timeout=2.0)
    assert not old_reader.is_alive()


def test_sleep_retry_wakes_on_cancel_and_aborts_on_detach():
    s_cancel = bridge.Session("/repo", "acp-cancel")
    timer = threading.Timer(0.1, s_cancel.cancelled.set)
    timer.start()
    try:
        t0 = time.monotonic()
        bridge._sleep_retry(s_cancel, 3.0)
        assert time.monotonic() - t0 < 1.0
    finally:
        timer.cancel()

    s_detached_before = bridge.Session("/repo", "acp-det-1")
    s_detached_before.detached.set()
    with pytest.raises(bridge.SessionDetached):
        bridge._sleep_retry(s_detached_before, 0.0)

    s_detached_during = bridge.Session("/repo", "acp-det-2")
    det_timer = threading.Timer(0.05, s_detached_during.detached.set)
    det_timer.start()
    try:
        t0 = time.monotonic()
        with pytest.raises(bridge.SessionDetached):
            bridge._sleep_retry(s_detached_during, 3.0)
        assert time.monotonic() - t0 < 1.0
    finally:
        det_timer.cancel()


def test_http_429_without_matching_text_and_describe_api_error():
    bare_429 = _http_error(429, b"", reason="Limit")
    refusal = bridge._capacity_refusal_from_http(bare_429)
    assert refusal is not None
    assert "429" in refusal.detail
    described = bridge.describe_api_error(bare_429, "creating session")
    assert "the remote concurrency or rate limit was reached" in described


def test_rate_limit_error_type_alone_matches_capacity_refusal():
    refusal = bridge._capacity_refusal_from_payload(
        {"type": "error", "error": {"type": "rate_limit_error", "message": "slow down"}}
    )
    assert refusal is not None
    assert "rate_limit_error" in refusal.detail


def test_backoff_delay_uses_jitter_within_expected_bounds(monkeypatch):
    monkeypatch.setattr(bridge, "CAPACITY_RETRY_BASE_S", 10.0)
    monkeypatch.setattr(bridge, "CAPACITY_RETRY_MAX_S", 45.0)
    samples = [bridge._capacity_backoff_delay(1, 90.0) for _ in range(50)]
    assert all(7.5 <= s <= 12.5 for s in samples), samples
    assert len(set(samples)) > 1, "expected jittered delays, got identical values"
    assert bridge._capacity_backoff_delay(1, 0.0) is None
    assert bridge._capacity_backoff_delay(3, 20.0) == 20.0


def test_system_payload_uses_narrow_startup_capacity_pattern():
    assert (
        bridge._capacity_refusal_from_payload(
            {"type": "system", "message": "HTTP 429 Too Many Requests from package mirror"}
        )
        is None
    )
    assert (
        bridge._capacity_refusal_from_payload(
            {"type": "system", "content": "upstream rate limit exceeded while fetching metadata"}
        )
        is None
    )
    refusal = bridge._capacity_refusal_from_payload({"type": "system", "message": TOO_MANY})
    assert refusal is not None
    assert "Too many tasks at once" in refusal.detail


def test_capacity_retry_calls_create_inside_posting_lock(env, monkeypatch):
    active_posting: list[str] = []
    create_locks: list[list[str]] = []
    real_posting = bridge.posting

    @contextlib.contextmanager
    def tracked_posting(item_id: str):
        with real_posting(item_id):
            active_posting.append(item_id)
            try:
                yield
            finally:
                active_posting.pop()

    streams = [
        [{"type": "env_manager_log", "data": {"content": TOO_MANY}}],
        [ASSISTANT_OK, RESULT_OK],
    ]

    def create(*_args, **_kwargs):
        create_locks.append(list(active_posting))
        cid = f"session_0000000000{len(env['created'])}"
        env["created"].append(cid)
        return cid

    monkeypatch.setattr(bridge, "posting", tracked_posting)
    monkeypatch.setattr(bridge, "create_cloud_session", create)
    monkeypatch.setattr(
        bridge,
        "stream_events",
        lambda cid, _after: _stream_from(streams[int(cid[-1])]),
    )
    _new_session()
    assert bridge.run_turn("acp-a", BRIEF, item_id="item-42") == "end_turn"
    assert create_locks == [["item-42"], ["item-42"]]
