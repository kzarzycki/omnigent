"""Sliding-window burn-rate monitor behind the circuit breaker.

``BurnRateBackend`` is the narrow seam the breaker reads and the usage chokepoints
write, so an APM or multi-replica backend can replace the default
``InMemoryBurnRateBackend`` without touching the breaker, fencing or UI. The default
is 100% in memory (a 10-second bucket ring per
``(session_id, root_conversation_id, user_id, harness, model)``), so the hot usage
path never writes to the database.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import threading
import time
from collections import defaultdict, deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

from omnigent.server.burn_rate_config import MAX_WINDOW_SECONDS, TokenWeights

BUCKET_SECONDS = 10
# Tool calls kept per session; the retry-loop heuristic and the Inbox card read them.
MAX_TOOL_CALLS = 20
# Distinct subscription-limit series kept per user, like the stored rate-limit map.
_MAX_LIMIT_SERIES_PER_USER = 16
# A ``resets_at`` that moves forward by more than this many seconds is a new window.
_RESET_SLACK_SECONDS = 60.0

UsageKey = tuple[str, str, str | None, str, str]


@dataclass(frozen=True)
class UsageSample:
    """One usage growth, already clamped to non-negative values."""

    session_id: str
    root_conversation_id: str
    user_id: str | None
    harness: str
    model: str
    usd: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0


@dataclass(frozen=True)
class RateLimitSample:
    """One subscription-window report, e.g. ``used_percent=62.5`` on a primary window."""

    user_id: str
    limit_id: str
    window: str
    used_percent: float
    resets_at: float | None = None


@dataclass(frozen=True)
class ToolCallSample:
    """A tool call (``is_error=None``) or the outcome of an earlier one."""

    session_id: str
    root_conversation_id: str
    tool_name: str
    args_hash: str
    call_id: str | None = None
    is_error: bool | None = None
    args_summary: str = ""
    cancelled: bool = False
    output_hash: str | None = None
    is_wait_poll: bool = False


@dataclass(frozen=True)
class ToolCallRecord:
    """A tracked call as the snapshot and the Inbox card show it."""

    ts: float
    tool_name: str
    args_hash: str
    is_error: bool | None
    call_id: str | None = None
    args_summary: str = ""
    cancelled: bool = False
    output_hash: str | None = None
    is_wait_poll: bool = False


@dataclass(frozen=True)
class SessionContribution:
    """One session's share of a spawn tree's burn inside the window."""

    session_id: str
    usd: float
    weighted_tokens: float
    raw_tokens: float


@dataclass(frozen=True)
class RootBurn:
    """One root session's burn inside a window."""

    root_conversation_id: str
    usd: float
    weighted_tokens: float
    raw_tokens: float
    last_activity: float
    session_ids: tuple[str, ...]


@dataclass(frozen=True)
class RetryLoop:
    """The worst retry-loop evidence of a spawn tree."""

    session_id: str | None = None
    identical_calls: int = 0
    tool_name: str | None = None
    consecutive_errors: int = 0
    error_session_id: str | None = None


@dataclass(frozen=True)
class SessionBurnSnapshot:
    """Burn of one root session (its spawn tree) inside the window."""

    root_conversation_id: str
    window_seconds: float
    usd: float
    weighted_tokens: float
    raw_tokens: float
    cumulative_usd: float
    cumulative_weighted_tokens: float
    cumulative_raw_tokens: float
    user_id: str | None
    harness: str
    # Sessions of the tree that burned inside the window, most recent last.
    active_session_ids: tuple[str, ...]
    retry: RetryLoop
    recent_tool_calls: tuple[ToolCallRecord, ...]
    last_activity: float
    # Sessions of the tree that burned inside the window, highest burn first.
    contributors: tuple[SessionContribution, ...] = ()


@dataclass(frozen=True)
class UserBurnSnapshot:
    """Burn of one user's fleet inside the window."""

    user_id: str
    window_seconds: float
    usd: float
    weighted_tokens: float
    raw_tokens: float
    # Largest ``used_percent`` rise over the window across the user's limit series.
    quota_velocity_percent: float
    # Roots that burned inside the window, highest burn first (idle roots are absent).
    roots: tuple[RootBurn, ...] = field(default_factory=tuple)


class BurnRateBackend(Protocol):
    """What the circuit breaker needs from a burn-rate store."""

    def record_usage(self, sample: UsageSample) -> None:
        """Add one usage growth."""

    def record_rate_limit(self, sample: RateLimitSample) -> None:
        """Add one subscription-window report."""

    def record_tool_call(self, call: ToolCallSample) -> None:
        """Add a tool call, or its outcome when ``is_error`` is set."""

    def snapshot_session(
        self, root_conversation_id: str, window_seconds: float, retry_window_seconds: float
    ) -> SessionBurnSnapshot | None:
        """Burn of a root session's spawn tree, or ``None`` when it has none on record."""

    def snapshot_user(self, user_id: str, window_seconds: float) -> UserBurnSnapshot | None:
        """Burn of a user's fleet, or ``None`` when the user has none on record."""


MAX_ARGS_SUMMARY_CHARS = 80


def summarize_tool_arguments(arguments: Any) -> str:
    """
    One short line describing a tool call's arguments, e.g. ``"command=ls -la"``.

    The summary is shown to the session's owner on the breaker's Inbox card, so it is cut
    to :data:`MAX_ARGS_SUMMARY_CHARS` characters on a single line.

    :param arguments: A JSON string, a mapping, or anything else (shown by ``repr``).
    :returns: The summary; empty when there are no arguments.
    """
    value: Any = arguments
    if isinstance(arguments, str):
        try:
            value = json.loads(arguments)
        except ValueError:
            value = arguments
    if isinstance(value, Mapping):
        text = ", ".join(f"{key}={_compact(item)}" for key, item in list(value.items())[:4])
    elif value is None:
        text = ""
    else:
        text = _compact(value)
    text = " ".join(text.split())
    if len(text) > MAX_ARGS_SUMMARY_CHARS:
        return text[: MAX_ARGS_SUMMARY_CHARS - 1] + "…"
    return text


def _compact(value: Any) -> str:
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, sort_keys=True, default=str, separators=(",", ":"))
    except (TypeError, ValueError):
        return repr(value)


def is_wait_poll(tool_name: str, arguments: Any) -> bool:
    """
    Whether a call only waits on a background code-mode script, e.g. ``{"wait": 3}``.

    :param tool_name: The called tool.
    :param arguments: A JSON string or a mapping.
    """
    if tool_name != "mcp__code-mode__repl":
        return False
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except ValueError:
            return False
    return (
        isinstance(arguments, Mapping)
        and "wait" in arguments
        and arguments.keys() <= {"wait", "seconds", "timeout"}
    )


def _canonical_hash(value: Any) -> str:
    if isinstance(value, str):
        if len(value) <= 65_536:
            try:
                text = json.dumps(json.loads(value), sort_keys=True, default=str)
            except ValueError:
                text = value
        else:
            text = value
    elif isinstance(value, Mapping | list | tuple):
        text = json.dumps(value, sort_keys=True, default=str)
    else:
        text = repr(value)
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:16]


def hash_tool_arguments(arguments: Any) -> str:
    """
    Stable short hash of a tool call's arguments: 16 hex characters.

    :param arguments: A JSON string, a mapping, or anything else (hashed by ``repr``).
    """
    return _canonical_hash(arguments)


def hash_tool_output(output: Any) -> str:
    """
    Stable short hash of a tool call's output payload: 16 hex characters.

    :param output: A tool result string, mapping, list, or other value.
    """
    return _canonical_hash(output)


@dataclass
class _Bucket:
    start: int
    usd: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0


@dataclass
class _Totals:
    usd: float = 0.0
    weighted: float = 0.0
    raw: float = 0.0


@dataclass
class _LimitPoint:
    ts: float
    used_percent: float
    resets_at: float | None


class InMemoryBurnRateBackend:
    """Single-replica ring buffer; every method is cheap and takes no database."""

    def __init__(
        self,
        *,
        weights: TokenWeights | None = None,
        clock: Callable[[], float] = time.time,
        max_window_seconds: float = MAX_WINDOW_SECONDS,
    ) -> None:
        self._weights = weights or TokenWeights()
        self._clock = clock
        self._retention = min(max_window_seconds, MAX_WINDOW_SECONDS)
        self._lock = threading.Lock()
        self._buckets: dict[UsageKey, deque[_Bucket]] = {}
        self._keys_by_root: dict[str, set[UsageKey]] = defaultdict(set)
        self._keys_by_user: dict[str, set[UsageKey]] = defaultdict(set)
        self._root_totals: dict[str, _Totals] = defaultdict(_Totals)
        self._calls: dict[str, deque[ToolCallRecord]] = {}
        self._call_root: dict[str, str] = {}
        self._limits: dict[tuple[str, str, str], deque[_LimitPoint]] = {}
        self._last_gc = 0.0

    # -- writes ---------------------------------------------------------

    def record_usage(self, sample: UsageSample) -> None:
        """Add one usage growth to its 10-second bucket."""
        if not (
            sample.usd
            or sample.input_tokens
            or sample.output_tokens
            or sample.cache_read_tokens
            or sample.cache_write_tokens
        ):
            return
        now = self._clock()
        start = int(now // BUCKET_SECONDS * BUCKET_SECONDS)
        key: UsageKey = (
            sample.session_id,
            sample.root_conversation_id,
            sample.user_id,
            sample.harness,
            sample.model,
        )
        weighted = self._weighted(
            sample.input_tokens,
            sample.output_tokens,
            sample.cache_read_tokens,
            sample.cache_write_tokens,
        )
        with self._lock:
            ring = self._buckets.get(key)
            if ring is None:
                ring = self._buckets[key] = deque()
                self._keys_by_root[sample.root_conversation_id].add(key)
                if sample.user_id is not None:
                    self._keys_by_user[sample.user_id].add(key)
            if not ring or ring[-1].start != start:
                ring.append(_Bucket(start=start))
            bucket = ring[-1]
            bucket.usd += sample.usd
            bucket.input_tokens += sample.input_tokens
            bucket.output_tokens += sample.output_tokens
            bucket.cache_read_tokens += sample.cache_read_tokens
            bucket.cache_write_tokens += sample.cache_write_tokens
            totals = self._root_totals[sample.root_conversation_id]
            totals.usd += sample.usd
            totals.weighted += weighted
            totals.raw += (
                sample.input_tokens
                + sample.output_tokens
                + sample.cache_read_tokens
                + sample.cache_write_tokens
            )
            self._collect_garbage_locked(now)

    def record_rate_limit(self, sample: RateLimitSample) -> None:
        """Add one subscription-window report to its (user, limit, window) series."""
        now = self._clock()
        series_key = (sample.user_id, sample.limit_id, sample.window)
        with self._lock:
            series = self._limits.get(series_key)
            if series is None:
                known = sum(1 for user, _, _ in self._limits if user == sample.user_id)
                if known >= _MAX_LIMIT_SERIES_PER_USER:
                    return
                series = self._limits[series_key] = deque()
            series.append(_LimitPoint(now, sample.used_percent, sample.resets_at))
            self._trim_limit_series(series, now)

    def record_tool_call(self, call: ToolCallSample) -> None:
        """Track a call, or set the outcome of the call with the same id."""
        now = self._clock()
        with self._lock:
            ring = self._calls.get(call.session_id)
            if ring is None:
                ring = self._calls[call.session_id] = deque(maxlen=MAX_TOOL_CALLS)
            self._call_root[call.session_id] = call.root_conversation_id
            if call.call_id is not None:
                for index, existing in enumerate(ring):
                    if existing.call_id == call.call_id:
                        if (
                            call.cancelled
                            or call.is_error is not None
                            or call.output_hash is not None
                        ):
                            cancelled = bool(call.cancelled or existing.cancelled)
                            is_error = (
                                False
                                if cancelled
                                else (
                                    call.is_error
                                    if call.is_error is not None
                                    else existing.is_error
                                )
                            )
                            output_hash = (
                                None
                                if cancelled
                                else (
                                    call.output_hash
                                    if call.output_hash is not None
                                    else existing.output_hash
                                )
                            )
                            ring[index] = ToolCallRecord(
                                existing.ts,
                                existing.tool_name,
                                existing.args_hash,
                                is_error,
                                existing.call_id,
                                existing.args_summary,
                                cancelled=cancelled,
                                output_hash=output_hash,
                                is_wait_poll=existing.is_wait_poll,
                            )
                        return
            if call.tool_name:
                ring.append(
                    ToolCallRecord(
                        now,
                        call.tool_name,
                        call.args_hash,
                        False if call.cancelled else call.is_error,
                        call.call_id,
                        call.args_summary,
                        cancelled=call.cancelled,
                        output_hash=None if call.cancelled else call.output_hash,
                        is_wait_poll=call.is_wait_poll,
                    )
                )

    def forget_session(self, session_id: str) -> None:
        """Drop a session's tool-call ring (usage buckets expire on their own)."""
        with self._lock:
            self._calls.pop(session_id, None)
            self._call_root.pop(session_id, None)

    # -- reads ----------------------------------------------------------

    def snapshot_session(
        self, root_conversation_id: str, window_seconds: float, retry_window_seconds: float
    ) -> SessionBurnSnapshot | None:
        """Aggregate a root's tree over the window and read its retry-loop evidence."""
        now = self._clock()
        cutoff = now - min(window_seconds, self._retention)
        with self._lock:
            keys = self._keys_by_root.get(root_conversation_id, set())
            usd = weighted = raw = 0.0
            last_activity = 0.0
            active: dict[str, float] = {}
            shares: dict[str, list[float]] = {}
            user_id: str | None = None
            harness = "unknown"
            for key in keys:
                u, w, r, last = self._sum_ring(self._buckets[key], cutoff)
                if last:
                    active[key[0]] = max(active.get(key[0], 0.0), last)
                    share = shares.setdefault(key[0], [0.0, 0.0, 0.0])
                    share[0] += u
                    share[1] += w
                    share[2] += r
                    if key[2] is not None:
                        user_id = key[2]
                    harness = key[3]
                usd, weighted, raw = usd + u, weighted + w, raw + r
                last_activity = max(last_activity, last)
            totals = self._root_totals.get(root_conversation_id)
            tree_sessions = [
                session
                for session, root in self._call_root.items()
                if root == root_conversation_id
            ]
            retry = self._retry_loop(tree_sessions, now - retry_window_seconds)
            recent = sorted(
                (rec for session in tree_sessions for rec in self._calls.get(session, ())),
                key=lambda rec: rec.ts,
            )[-5:]
        if totals is None and not tree_sessions:
            return None
        return SessionBurnSnapshot(
            root_conversation_id=root_conversation_id,
            window_seconds=window_seconds,
            usd=usd,
            weighted_tokens=weighted,
            raw_tokens=raw,
            cumulative_usd=totals.usd if totals else 0.0,
            cumulative_weighted_tokens=totals.weighted if totals else 0.0,
            cumulative_raw_tokens=totals.raw if totals else 0.0,
            user_id=user_id,
            harness=harness,
            active_session_ids=tuple(sorted(active, key=active.__getitem__)),
            retry=retry,
            recent_tool_calls=tuple(recent),
            last_activity=last_activity,
            contributors=tuple(
                sorted(
                    (SessionContribution(sid, s[0], s[1], s[2]) for sid, s in shares.items()),
                    key=lambda c: (c.usd, c.weighted_tokens, c.raw_tokens),
                    reverse=True,
                )
            ),
        )

    def snapshot_user(self, user_id: str, window_seconds: float) -> UserBurnSnapshot | None:
        """Aggregate a user's fleet over the window, roots ranked by burn."""
        now = self._clock()
        cutoff = now - min(window_seconds, self._retention)
        with self._lock:
            keys = self._keys_by_user.get(user_id, set())
            per_root: dict[str, list[float]] = {}
            root_sessions: dict[str, set[str]] = defaultdict(set)
            for key in keys:
                u, w, r, last = self._sum_ring(self._buckets[key], cutoff)
                if not last:
                    continue
                acc = per_root.setdefault(key[1], [0.0, 0.0, 0.0, 0.0])
                acc[0] += u
                acc[1] += w
                acc[2] += r
                acc[3] = max(acc[3], last)
                root_sessions[key[1]].add(key[0])
            velocity = 0.0
            has_limits = False
            for (user, _limit, _window), series in self._limits.items():
                if user != user_id:
                    continue
                has_limits = True
                velocity = max(velocity, self._velocity(series, cutoff))
        if not per_root and not has_limits:
            return None
        roots = tuple(
            sorted(
                (
                    RootBurn(root, a[0], a[1], a[2], a[3], tuple(sorted(root_sessions[root])))
                    for root, a in per_root.items()
                ),
                key=lambda burn: (burn.usd, burn.weighted_tokens, burn.raw_tokens),
                reverse=True,
            )
        )
        return UserBurnSnapshot(
            user_id=user_id,
            window_seconds=window_seconds,
            usd=sum(r.usd for r in roots),
            weighted_tokens=sum(r.weighted_tokens for r in roots),
            raw_tokens=sum(r.raw_tokens for r in roots),
            quota_velocity_percent=velocity,
            roots=roots,
        )

    # -- internals ------------------------------------------------------

    def _weighted(
        self, uncached_input: int, output: int, cache_read: int, cache_write: int
    ) -> float:
        """Cache-weighted tokens: output + uncached input + weighted cache reads and writes."""
        return (
            output
            + uncached_input
            + self._weights.cache_read * cache_read
            + self._weights.cache_write * cache_write
        )

    def _sum_ring(self, ring: deque[_Bucket], cutoff: float) -> tuple[float, float, float, float]:
        """Sum buckets that end after *cutoff*; the last value is the newest bucket's end."""
        usd = weighted = raw = last = 0.0
        for bucket in ring:
            end = bucket.start + BUCKET_SECONDS
            if end <= cutoff:
                continue
            usd += bucket.usd
            weighted += self._weighted(
                bucket.input_tokens,
                bucket.output_tokens,
                bucket.cache_read_tokens,
                bucket.cache_write_tokens,
            )
            raw += (
                bucket.input_tokens
                + bucket.output_tokens
                + bucket.cache_read_tokens
                + bucket.cache_write_tokens
            )
            last = float(end)
        return usd, weighted, raw, last

    def _retry_loop(self, sessions: list[str], cutoff: float) -> RetryLoop:
        best_identical = best_errors = 0
        identical_session = error_session = identical_tool = None
        for session in sessions:
            window = [rec for rec in self._calls.get(session, ()) if rec.ts >= cutoff]
            counts: dict[tuple[str, str, str | None], int] = defaultdict(int)
            for rec in window:
                # A successful wait on a background job is progress, however often it repeats.
                if rec.cancelled or (rec.is_wait_poll and rec.is_error is False):
                    continue
                # Completed non-error calls with distinct outputs show progress
                # (e.g. status polls or empty-arg ACP calls), not a stuck loop.
                output_key = (
                    rec.output_hash
                    if rec.is_error is False and rec.output_hash is not None
                    else None
                )
                counts[(rec.tool_name, rec.args_hash, output_key)] += 1
            for (tool, _args, _output), count in counts.items():
                if count > best_identical:
                    best_identical, identical_session, identical_tool = count, session, tool
            streak = 0
            for rec in reversed(window):
                if rec.cancelled:
                    continue
                if not rec.is_error:
                    break
                streak += 1
            if streak > best_errors:
                best_errors, error_session = streak, session
        return RetryLoop(
            session_id=identical_session,
            identical_calls=best_identical,
            tool_name=identical_tool,
            consecutive_errors=best_errors,
            error_session_id=error_session,
        )

    def _trim_limit_series(self, series: deque[_LimitPoint], now: float) -> None:
        """Drop points older than the retention, keeping one older point as the baseline."""
        cutoff = now - self._retention
        while len(series) > 1 and series[1].ts <= cutoff:
            series.popleft()

    @staticmethod
    def _velocity(series: deque[_LimitPoint], cutoff: float) -> float:
        """
        Sum the rises of ``used_percent`` since *cutoff*, never across a window reset.

        A reset is a ``resets_at`` that moved forward or a ``used_percent`` that
        dropped; the step across it contributes nothing, so a rollover from 95% to 3%
        is not a spike.
        """
        points = list(series)
        total = 0.0
        for previous, current in itertools.pairwise(points):
            if current.ts <= cutoff:
                continue
            reset = current.used_percent < previous.used_percent or (
                previous.resets_at is not None
                and current.resets_at is not None
                and current.resets_at > previous.resets_at + _RESET_SLACK_SECONDS
            )
            if not reset:
                total += current.used_percent - previous.used_percent
        return total

    def _collect_garbage_locked(self, now: float) -> None:
        """Drop expired buckets and idle tool-call rings at most once a minute."""
        if now - self._last_gc < 60:
            return
        self._last_gc = now
        cutoff = now - self._retention
        for key, ring in list(self._buckets.items()):
            while ring and ring[0].start + BUCKET_SECONDS <= cutoff:
                ring.popleft()
            if not ring:
                del self._buckets[key]
                self._keys_by_root[key[1]].discard(key)
                if not self._keys_by_root[key[1]]:
                    del self._keys_by_root[key[1]]
                    self._root_totals.pop(key[1], None)
                if key[2] is not None:
                    self._keys_by_user[key[2]].discard(key)
                    if not self._keys_by_user[key[2]]:
                        del self._keys_by_user[key[2]]
        for session, calls in list(self._calls.items()):
            if not calls or calls[-1].ts <= cutoff:
                del self._calls[session]
                self._call_root.pop(session, None)
        for series_key, series in list(self._limits.items()):
            if series[-1].ts <= cutoff:
                del self._limits[series_key]
