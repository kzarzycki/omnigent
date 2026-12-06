"""The burn-rate monitor, its config and the zero-database hot path."""

from __future__ import annotations

import pytest

from omnigent.server.burn_rate_config import BreakerMode, burn_rate_setting
from omnigent.server.burn_rate_monitor import (
    BUCKET_SECONDS,
    InMemoryBurnRateBackend,
    RateLimitSample,
    ToolCallSample,
    UsageSample,
    hash_tool_arguments,
    hash_tool_output,
    summarize_tool_arguments,
)
from omnigent.server.circuit_breaker import (
    CircuitBreaker,
    tool_output_is_cancelled,
    tool_output_is_error,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

WINDOW = 600.0
RETRY_WINDOW = 120.0


class FakeClock:
    """A settable clock the backend and breaker read."""

    def __init__(self, now: float = 1_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _usage(root: str = "root", session: str = "root", user: str = "alice", **kw) -> UsageSample:
    return UsageSample(
        session_id=session,
        root_conversation_id=root,
        user_id=user,
        harness="claude-native",
        model="m",
        **kw,
    )


def test_sliding_window_signals_and_expiry() -> None:
    clock = FakeClock()
    backend = InMemoryBurnRateBackend(clock=clock)

    backend.record_usage(
        _usage(
            usd=1.0,
            input_tokens=1000,
            output_tokens=500,
            cache_read_tokens=10_000,
            cache_write_tokens=400,
        )
    )
    clock.advance(BUCKET_SECONDS * 3)
    backend.record_usage(_usage(usd=0.5, input_tokens=200, output_tokens=100))

    snap = backend.snapshot_session("root", WINDOW, RETRY_WINDOW)
    assert snap is not None
    assert snap.usd == pytest.approx(1.5)
    # output + uncached input + 0.1 * cache_read + 1.25 * cache_write
    assert snap.weighted_tokens == pytest.approx(500 + 1000 + 1000 + 500 + 200 + 100)
    # input + output + cache_read + cache_write
    assert snap.raw_tokens == pytest.approx(1000 + 500 + 10_000 + 400 + 200 + 100)

    # The first 10-second bucket leaves the window; the newer one stays.
    clock.advance(WINDOW - BUCKET_SECONDS * 2)
    aged = backend.snapshot_session("root", WINDOW, RETRY_WINDOW)
    assert aged is not None
    assert aged.usd == pytest.approx(0.5)
    assert aged.weighted_tokens == pytest.approx(300)
    # Cumulative totals keep what already expired, for the escalation watchdog.
    assert aged.cumulative_usd == pytest.approx(1.5)

    # Everything has expired a window after the last sample.
    clock.advance(WINDOW)
    empty = backend.snapshot_session("root", WINDOW, RETRY_WINDOW)
    assert empty is not None and empty.usd == 0 and empty.raw_tokens == 0
    assert empty.active_session_ids == ()


def test_subscription_quota_velocity_ignores_window_resets() -> None:
    clock = FakeClock()
    backend = InMemoryBurnRateBackend(clock=clock)

    def report(used: float, resets_at: float) -> None:
        backend.record_rate_limit(
            RateLimitSample("alice", "codex", "primary", used_percent=used, resets_at=resets_at)
        )

    report(40.0, resets_at=clock.now + 3600)
    clock.advance(60)
    report(55.0, resets_at=clock.now + 3540)
    snap = backend.snapshot_user("alice", WINDOW)
    assert snap is not None and snap.quota_velocity_percent == pytest.approx(15.0)

    # The window rolls over: 55% -> 3% is not a spike, and the rise after it counts.
    clock.advance(60)
    report(3.0, resets_at=clock.now + 18_000)
    clock.advance(60)
    report(8.0, resets_at=clock.now + 17_940)
    snap = backend.snapshot_user("alice", WINDOW)
    assert snap is not None and snap.quota_velocity_percent == pytest.approx(15.0 + 5.0)

    # A reset reported with a higher percent but a later resets_at is also a boundary.
    clock.advance(60)
    report(60.0, resets_at=clock.now + 36_000)
    snap = backend.snapshot_user("alice", WINDOW)
    assert snap is not None and snap.quota_velocity_percent == pytest.approx(20.0)

    # Rises older than the window no longer count.
    clock.advance(WINDOW + 1)
    snap = backend.snapshot_user("alice", WINDOW)
    assert snap is not None and snap.quota_velocity_percent == 0.0


def test_retry_loop_heuristic() -> None:
    clock = FakeClock()
    backend = InMemoryBurnRateBackend(clock=clock)
    args = hash_tool_arguments('{"path": "a.txt", "mode": "r"}')
    assert args == hash_tool_arguments({"mode": "r", "path": "a.txt"})

    for index in range(7):
        backend.record_tool_call(ToolCallSample("s1", "root", "read_file", args, f"c{index}"))
        clock.advance(2)
    backend.record_tool_call(ToolCallSample("s1", "root", "bash", hash_tool_arguments("ls"), "x"))
    snap = backend.snapshot_session("root", WINDOW, RETRY_WINDOW)
    assert snap is not None
    assert (snap.retry.session_id, snap.retry.tool_name) == ("s1", "read_file")
    assert snap.retry.identical_calls == 7

    # An outcome updates the call it names (and a replayed call id adds nothing).
    for index in range(3):
        backend.record_tool_call(
            ToolCallSample("s2", "root", "bash", hash_tool_arguments(f"cmd {index}"), f"e{index}")
        )
        backend.record_tool_call(ToolCallSample("s2", "root", "", "", f"e{index}", is_error=True))
    backend.record_tool_call(ToolCallSample("s2", "root", "bash", "dup", "e0"))
    snap = backend.snapshot_session("root", WINDOW, RETRY_WINDOW)
    assert snap is not None
    assert snap.retry.consecutive_errors == 3 and snap.retry.error_session_id == "s2"

    # A success breaks the error streak, and old calls leave the short window.
    backend.record_tool_call(ToolCallSample("s2", "root", "bash", "ok", "fine", is_error=False))
    snap = backend.snapshot_session("root", WINDOW, RETRY_WINDOW)
    assert snap is not None and snap.retry.consecutive_errors == 0
    clock.advance(RETRY_WINDOW + 5)
    snap = backend.snapshot_session("root", WINDOW, RETRY_WINDOW)
    assert snap is not None and snap.retry.identical_calls == 0
    # Only the last 20 calls per session are kept.
    for index in range(30):
        backend.record_tool_call(ToolCallSample("s3", "root", "t", str(index), f"k{index}"))
    snap = backend.snapshot_session("root", WINDOW, RETRY_WINDOW)
    assert snap is not None and len(snap.recent_tool_calls) == 5


def test_tool_output_error_detection() -> None:
    assert tool_output_is_error({"call_id": "c", "output": "ok", "is_error": True})
    assert tool_output_is_error({"call_id": "c", "output": "  Error: no such file"})
    assert tool_output_is_error(
        {"call_id": "c", "output": "<tool_use_error>nope</tool_use_error>"}
    )
    assert not tool_output_is_error({"call_id": "c", "output": "3 errors fixed"})
    assert not tool_output_is_error({"call_id": "c"})


def test_tool_output_cancellation_is_not_counted_as_error() -> None:
    cancelled_payloads = [
        {
            "call_id": "c1",
            "is_error": True,
            "output": "<tool_use_error>Sibling tool call errored</tool_use_error>",
        },
        {"call_id": "c2", "output": "<tool_use_error>Sibling tool call errored</tool_use_error>"},
        {
            "call_id": "c3",
            "is_error": True,
            "output": "[Cancelled — tool execution was interrupted.]",
        },
        {
            "call_id": "c4",
            "is_error": True,
            "output": "[Request interrupted by user for tool use]",
        },
        {"call_id": "c5", "is_error": True, "output": "[Request interrupted by user]"},
        {
            "call_id": "c6",
            "is_error": True,
            "output": "Omnigent tool call cancelled before dispatch",
        },
        {
            "call_id": "c7",
            "is_error": True,
            "output": "Tool call cancelled; completion is unknown",
        },
        {"call_id": "c8", "is_error": True, "output": "ok", "cancelled": True},
        {"call_id": "c9", "is_error": True, "output": "Error: stopped", "interrupted": True},
        {"call_id": "c10", "is_error": True, "output": "Error: stopped", "status": "cancelled"},
    ]
    for payload in cancelled_payloads:
        assert tool_output_is_cancelled(payload), payload
        assert not tool_output_is_error(payload), payload

    # Real failures (including timeouts or generic error text mentioning cancel) stay errors.
    real_errors = [
        {"call_id": "e1", "is_error": True, "output": "Error: failed to cancel order #123"},
        {"call_id": "e2", "output": "Error: interrupt handler missing"},
        {
            "call_id": "e3",
            "is_error": True,
            "output": "<tool_use_error>File does not exist</tool_use_error>",
        },
        {
            "call_id": "e4",
            "is_error": True,
            "output": "Execution cancelled: timed out after 120s",
        },
        {"call_id": "e5", "is_error": True, "output": "Error: context canceled"},
    ]
    for payload in real_errors:
        assert not tool_output_is_cancelled(payload), payload
        assert tool_output_is_error(payload), payload


def test_cancelled_parallel_calls_do_not_increment_retry_loop_counters() -> None:
    clock = FakeClock()
    backend = InMemoryBurnRateBackend(clock=clock)
    same_args = hash_tool_arguments({"cmd": "pytest"})

    # One real failure + 9 cancelled parallel siblings must stay at 1 error, not 10.
    backend.record_tool_call(ToolCallSample("s1", "root", "bash", same_args, "c0"))
    backend.record_tool_call(ToolCallSample("s1", "root", "", "", "c0", is_error=True))
    for idx in range(1, 10):
        backend.record_tool_call(ToolCallSample("s1", "root", "bash", same_args, f"c{idx}"))
        backend.record_tool_call(
            ToolCallSample("s1", "root", "", "", f"c{idx}", is_error=True, cancelled=True)
        )
    snap = backend.snapshot_session("root", WINDOW, RETRY_WINDOW)
    assert snap is not None
    assert snap.retry.consecutive_errors == 1
    assert snap.retry.identical_calls == 1
    # Merged cancelled records (window keeps last 5) must clear is_error to False.
    cancelled_merged = [r for r in snap.recent_tool_calls if r.cancelled]
    assert len(cancelled_merged) == 5
    assert all(r.is_error is False for r in cancelled_merged)

    # New (unmatched) cancelled record with is_error=True also forces is_error=False.
    backend.record_tool_call(
        ToolCallSample(
            "s3", "root3", "bash", same_args, "unmatched-1", is_error=True, cancelled=True
        )
    )
    snap3 = backend.snapshot_session("root3", WINDOW, RETRY_WINDOW)
    assert snap3 is not None
    assert snap3.retry.consecutive_errors == 0
    assert snap3.retry.identical_calls == 0
    assert len(snap3.recent_tool_calls) == 1
    assert snap3.recent_tool_calls[0].cancelled is True
    assert snap3.recent_tool_calls[0].is_error is False

    # Pure batch of cancelled calls produces zero consecutive errors and zero identical calls.
    for idx in range(10):
        backend.record_tool_call(ToolCallSample("s2", "root2", "read", same_args, f"x{idx}"))
        backend.record_tool_call(
            ToolCallSample("s2", "root2", "", "", f"x{idx}", is_error=False, cancelled=True)
        )
    snap2 = backend.snapshot_session("root2", WINDOW, RETRY_WINDOW)
    assert snap2 is not None
    assert snap2.retry.consecutive_errors == 0
    assert snap2.retry.identical_calls == 0


class _CountingStore:
    """Wraps a real store and counts every call the breaker makes through it."""

    def __init__(self, store: SqlAlchemyConversationStore) -> None:
        self._store = store
        self.calls: list[str] = []

    def __getattr__(self, name: str):
        attribute = getattr(self._store, name)
        if not callable(attribute):
            return attribute

        def counted(*args, **kwargs):
            self.calls.append(name)
            return attribute(*args, **kwargs)

        return counted


class _NoActions:
    async def interrupt(self, session_id: str) -> bool:
        raise AssertionError("nothing should trip")

    async def warn(self, session_id: str, message: str) -> bool:
        raise AssertionError("nothing should warn")

    async def hard_stop(self, session_id: str) -> bool:
        raise AssertionError("nothing should trip")


def test_hot_path_zero_extra_db_writes(db_uri: str) -> None:
    real = SqlAlchemyConversationStore(db_uri)
    root = real.create_conversation()
    child = real.create_conversation(parent_conversation_id=root.id)
    child = real.get_conversation(child.id)
    store = _CountingStore(real)
    clock = FakeClock()
    breaker = CircuitBreaker(
        burn_rate_setting({"burn_rate_circuit_breaker": {"mode": "enforce"}}),
        conversation_store=store,  # type: ignore[arg-type]
        actions=_NoActions(),
        clock=clock,
        min_eval_interval_seconds=0,
        harness_resolver=lambda _conv: "claude-native",
    )

    def ingest() -> None:
        breaker.observe_usage(
            child,
            usd=0.01,
            input_tokens=100,
            output_tokens=50,
            cache_read_tokens=1000,
            cache_write_tokens=10,
            model="m",
        )
        breaker.observe_tool_call(child.id, "read_file", {"path": "a"}, "call-1")
        breaker.observe_tool_result(child.id, "call-1", False)
        breaker.observe_rate_limits(
            child, {"limit_id": "codex", "primary": {"used_percent": 1.0, "resets_at": 5}}
        )
        clock.advance(1)

    # The first sample of a session resolves its owner once (reads only).
    ingest()
    assert not {"set_labels", "set_session_usage", "update_conversation"} & set(store.calls)

    # After that, ingestion touches the store neither to read nor to write.
    store.calls.clear()
    for _ in range(25):
        ingest()
    assert store.calls == []
    assert breaker.backend.snapshot_session(root.id, WINDOW, RETRY_WINDOW).usd > 0  # type: ignore[union-attr]


def test_setting_defaults_and_validation() -> None:
    assert burn_rate_setting({}).mode is BreakerMode.OFF
    assert not burn_rate_setting({"burn_rate_circuit_breaker": "audit"}).active
    assert burn_rate_setting({"burn_rate_circuit_breaker": {"mode": "bogus"}}).mode is (
        BreakerMode.OFF
    )

    setting = burn_rate_setting({"burn_rate_circuit_breaker": {"mode": "audit"}})
    assert setting.mode is BreakerMode.AUDIT
    assert (setting.window_seconds, setting.warn_ratio) == (600.0, 0.7)
    assert (setting.escalation_grace_seconds, setting.settle_seconds) == (30.0, 5.0)
    assert (setting.session.usd, setting.session.weighted_tokens) == (5.0, 1_500_000.0)
    assert setting.session.raw_tokens == 15_000_000.0
    assert (setting.retry.identical_calls, setting.retry.consecutive_errors) == (8, 10)
    assert setting.retry.window_seconds == 120.0
    assert (setting.user.usd, setting.user.weighted_tokens, setting.user.raw_tokens) == (
        25.0,
        5_000_000.0,
        50_000_000.0,
    )
    assert (setting.user.quota_velocity_percent, setting.user.quota_velocity_warn_percent) == (
        25.0,
        15.0,
    )
    assert (setting.weights.cache_read, setting.weights.cache_write) == (0.1, 1.25)

    tuned = burn_rate_setting(
        {
            "burn_rate_circuit_breaker": {
                "mode": "enforce",
                "window": "5m",
                "warn_ratio": 0.5,
                "escalation_grace_seconds": 2,
                "settle_seconds": 10,
                "weights": {"cache_read": 0.2},
                "session": {"usd": 1.5, "raw_tokens": "off", "retry_loop": {"window": "30s"}},
                "user": {"quota_velocity_percent": -4},
                "exclude": {
                    "users": ["bot"],
                    "projects": ["p1"],
                    "labels": ["omni.role=verifier"],
                },
            }
        }
    )
    assert tuned.window_seconds == 300.0 and tuned.warn_ratio == 0.5
    # The grace window can never end before the settle window does.
    assert (tuned.settle_seconds, tuned.escalation_grace_seconds) == (10.0, 10.0)
    assert tuned.weights.cache_read == 0.2 and tuned.weights.cache_write == 1.25
    assert tuned.session.usd == 1.5 and tuned.session.raw_tokens is None
    assert tuned.retry.window_seconds == 30.0
    assert tuned.user.quota_velocity_percent == 25.0  # invalid value keeps the default
    assert tuned.exclude_users == {"bot"} and tuned.exclude_projects == {"p1"}
    assert tuned.exclude_labels == {("omni.role", "verifier")}

    # No window is retained longer than an hour.
    assert (
        burn_rate_setting(
            {"burn_rate_circuit_breaker": {"mode": "audit", "window": "5h"}}
        ).window_seconds
        == 3600.0
    )


def test_tool_call_summaries_and_session_contributors_feed_the_inbox_card() -> None:
    clock = FakeClock()
    backend = InMemoryBurnRateBackend(clock=clock)

    # A call keeps a short single-line summary of its arguments, kept when the outcome lands.
    summary = summarize_tool_arguments('{"command": "pytest -x\\n  tests/", "timeout": 30}')
    assert summary == "command=pytest -x tests/, timeout=30"
    assert summarize_tool_arguments({"data": "x" * 500}).endswith("…")
    assert len(summarize_tool_arguments({"data": "x" * 500})) == 80
    assert summarize_tool_arguments(None) == "" and summarize_tool_arguments("ls -la") == "ls -la"
    backend.record_tool_call(
        ToolCallSample("s1", "root", "bash", "h", "c1", args_summary="command=ls")
    )
    backend.record_tool_call(ToolCallSample("s1", "root", "", "", "c1", is_error=True))
    snap = backend.snapshot_session("root", WINDOW, RETRY_WINDOW)
    assert snap is not None
    [call] = snap.recent_tool_calls
    assert (call.tool_name, call.args_summary, call.is_error) == ("bash", "command=ls", True)

    # Sessions of the tree are ranked by what they burned inside the window.
    backend.record_usage(_usage(session="root", usd=1.0, input_tokens=100))
    backend.record_usage(_usage(session="child-a", usd=4.0, output_tokens=900))
    backend.record_usage(_usage(session="child-b", usd=2.5))
    clock.advance(WINDOW + 30)
    backend.record_usage(_usage(session="child-c", usd=0.5))
    snap = backend.snapshot_session("root", WINDOW, RETRY_WINDOW)
    assert snap is not None
    assert [(c.session_id, c.usd) for c in snap.contributors] == [("child-c", 0.5)]
    clock.advance(-WINDOW)


def test_retry_loop_is_output_aware_for_completed_non_error_calls() -> None:
    clock = FakeClock()
    backend = InMemoryBurnRateBackend(clock=clock)
    empty_args = hash_tool_arguments({})

    # Canonical output hashing normalizes JSON key order and handles large strings.
    assert hash_tool_output('{"b": 2, "a": 1}') == hash_tool_output('{"a": 1, "b": 2}')
    assert hash_tool_output("task-1: running") != hash_tool_output("task-2: running")
    large = "x" * 70_000
    assert hash_tool_output(large) == hash_tool_output(large)
    assert hash_tool_output(large + "1") != hash_tool_output(large + "2")

    # 1) 10 empty-arg manage_task polls with distinct non-error outputs stay at identical_calls=1.
    for idx in range(10):
        backend.record_tool_call(
            ToolCallSample("s-poll", "r-poll", "manage_task", empty_args, f"p{idx}")
        )
        backend.record_tool_call(
            ToolCallSample(
                "s-poll",
                "r-poll",
                "",
                "",
                f"p{idx}",
                is_error=False,
                output_hash=hash_tool_output(f"task-{idx}: running"),
            )
        )
    snap_poll = backend.snapshot_session("r-poll", WINDOW, RETRY_WINDOW)
    assert snap_poll is not None
    assert snap_poll.retry.identical_calls == 1
    assert snap_poll.retry.consecutive_errors == 0

    # 2) 8 non-error calls with the exact same output STILL accumulate to 8.
    same_out = hash_tool_output("unchanged output")
    for idx in range(8):
        backend.record_tool_call(
            ToolCallSample("s-same", "r-same", "read_file", empty_args, f"u{idx}")
        )
        backend.record_tool_call(
            ToolCallSample(
                "s-same", "r-same", "", "", f"u{idx}", is_error=False, output_hash=same_out
            )
        )
    snap_same = backend.snapshot_session("r-same", WINDOW, RETRY_WINDOW)
    assert snap_same is not None
    assert snap_same.retry.identical_calls == 8
    assert snap_same.retry.tool_name == "read_file"

    # 3) 8 failing calls with differing error outputs STILL accumulate to 8 identical calls.
    for idx in range(8):
        backend.record_tool_call(ToolCallSample("s-err", "r-err", "bash", empty_args, f"e{idx}"))
        backend.record_tool_call(
            ToolCallSample(
                "s-err",
                "r-err",
                "",
                "",
                f"e{idx}",
                is_error=True,
                output_hash=hash_tool_output(f"Error at t={idx}"),
            )
        )
    snap_err = backend.snapshot_session("r-err", WINDOW, RETRY_WINDOW)
    assert snap_err is not None
    assert snap_err.retry.identical_calls == 8
    assert snap_err.retry.consecutive_errors == 8

    # 4) 8 unanswered calls (no output yet) STILL accumulate to 8.
    for idx in range(8):
        backend.record_tool_call(ToolCallSample("s-pend", "r-pend", "bash", empty_args, f"n{idx}"))
    snap_pend = backend.snapshot_session("r-pend", WINDOW, RETRY_WINDOW)
    assert snap_pend is not None
    assert snap_pend.retry.identical_calls == 8

    # 5) Cancelled update clears output_hash and excludes the call from identical_calls.
    backend.record_tool_call(ToolCallSample("s-canc", "r-canc", "bash", empty_args, "c1"))
    backend.record_tool_call(
        ToolCallSample(
            "s-canc",
            "r-canc",
            "",
            "",
            "c1",
            is_error=False,
            cancelled=True,
            output_hash=hash_tool_output("ignored"),
        )
    )
    snap_canc = backend.snapshot_session("r-canc", WINDOW, RETRY_WINDOW)
    assert snap_canc is not None
    assert snap_canc.retry.identical_calls == 0
    assert snap_canc.recent_tool_calls[0].output_hash is None
