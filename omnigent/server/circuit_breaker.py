"""Burn-rate circuit breaker: evaluates the monitor, then fences and cuts a runaway.

The usage chokepoints feed ``CircuitBreaker`` (in memory, no database); it reads the
sliding-window snapshots of a ``BurnRateBackend`` and, on a trip in ``enforce`` mode:

1. installs a fence on the root session, persisted as a server-internal label so it
   survives a restart, which blocks follow-up messages, scheduled fires and the
   ``request`` / ``tool_call`` policy phases;
2. interrupts the offending sessions (tier 1);
3. watches for the burn to continue after a short settle window and, if it does,
   hard-stops them (tier 2).

``audit`` mode runs the same evaluation and only logs and counts the trips. The
database is touched only when a trip fires or a fence is lifted.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import threading
import time
from collections import deque
from collections.abc import Awaitable, Callable, Coroutine, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, Protocol

from omnigent.runtime import usage_metrics
from omnigent.runtime.policies.session_fence import set_session_fence_check
from omnigent.server.burn_rate_config import (
    BURN_RATE_KEY,
    BreakerMode,
    BurnRateSetting,
    ScopeThresholds,
    burn_rate_setting,
)
from omnigent.server.burn_rate_monitor import (
    BurnRateBackend,
    InMemoryBurnRateBackend,
    RateLimitSample,
    RootBurn,
    SessionBurnSnapshot,
    ToolCallSample,
    UsageSample,
    hash_tool_arguments,
    hash_tool_output,
    is_wait_poll,
    summarize_tool_arguments,
)
from omnigent.server.circuit_breaker_budget import (
    BUDGET_LABEL_KEY,
    MAX_BUDGET_TTL_SECONDS,
    TreeBudget,
    apply_budget,
    build_budget,
)
from omnigent.server.circuit_breaker_inbox import (
    AlertContributor,
    AlertToolCall,
    BreakerAlert,
    BreakerInboxNotifier,
)
from omnigent.server.circuit_breaker_preferences import (
    BreakerPreferences,
    EffectiveBreaker,
    ceiling_enforced,
    resolve_effective,
)
from omnigent.server.feature_flags import Feature

if TYPE_CHECKING:
    from omnigent.entities.conversation import Conversation
    from omnigent.server.feature_flags import FeatureFlags
    from omnigent.stores.conversation_store import ConversationStore
    from omnigent.stores.inbox_item_store import InboxItemStore
    from omnigent.stores.user_settings_store import UserSettingsStore

logger = logging.getLogger(__name__)

# Server-internal root-session label holding the persisted fence as JSON.
FENCE_LABEL_KEY = "omnigent.burn_rate_fence"
_SESSION_INFO_CACHE_MAX = 20_000
_PENDING_CALLS_PER_SESSION_MAX = 64
_ERROR_OUTPUT_PREFIXES = ("error", "<tool_use_error>", "tool error", "traceback (most recent")
_CANCELLED_STATUSES = frozenset({"cancelled", "canceled", "interrupted"})
_CANCELLED_OUTPUT_EXACT = frozenset(
    {
        "sibling tool call errored",
        "[cancelled — tool execution was interrupted.]",
        "[cancelled - tool execution was interrupted.]",
        "omnigent tool call cancelled before dispatch",
        "tool call cancelled; completion is unknown",
    }
)
_CANCELLED_OUTPUT_PREFIXES = (
    "[request interrupted by user",
    "request interrupted by user",
    "sibling tool call errored",
    "cancelled due to sibling",
    "canceled due to sibling",
    "parallel tool call cancelled",
    "parallel tool call canceled",
    "parallel tool call interrupted",
)

Scope = Literal["session", "user"]
Signal = Literal["usd", "weighted_tokens", "raw_tokens", "quota_velocity", "retry_loop"]


@dataclass(frozen=True)
class Fence:
    """A trip fence on one root session, persisted as that session's label."""

    root_conversation_id: str
    scope: Scope
    signal: str
    tripped_at: float
    expires_at: float
    value: float
    threshold: float
    window_seconds: float
    offender_session_id: str | None = None

    @property
    def trip_id(self) -> str:
        """The id the resume and stop routes take: the fenced root session's id."""
        return self.root_conversation_id

    @property
    def reason(self) -> str:
        """What the fence says to a user, e.g. §§this session tree burned 6 USD in 10m§§."""
        return _describe_signal(
            self.scope, self.signal, self.value, self.threshold, self.window_seconds
        )

    def to_label(self) -> str:
        """Serialize for the root session's label, which holds at most 256 characters."""
        data: dict[str, Any] = {
            "scope": self.scope,
            "signal": self.signal,
            "tripped_at": round(self.tripped_at, 1),
            "expires_at": round(self.expires_at, 1),
            "value": round(self.value, 4),
            "threshold": round(self.threshold, 4),
            "window_seconds": round(self.window_seconds, 1),
        }
        if self.offender_session_id:
            data["offender"] = self.offender_session_id
        return json.dumps(data, sort_keys=True, separators=(",", ":"))

    @classmethod
    def from_label(cls, root_conversation_id: str, value: str | None) -> Fence | None:
        """Parse a stored label; malformed or empty values mean no fence."""
        if not value:
            return None
        try:
            data = json.loads(value)
            return cls(
                root_conversation_id=root_conversation_id,
                scope=data["scope"],
                signal=data["signal"],
                tripped_at=float(data["tripped_at"]),
                expires_at=float(data["expires_at"]),
                value=float(data["value"]),
                threshold=float(data["threshold"]),
                window_seconds=float(data["window_seconds"]),
                offender_session_id=data.get("offender"),
            )
        except (ValueError, TypeError, KeyError):
            logger.warning("Ignoring an unreadable %s label", FENCE_LABEL_KEY)
            return None


@dataclass(frozen=True)
class _Trip:
    """One signal over its level, ready to act on."""

    scope: Scope
    signal: Signal
    value: float
    threshold: float
    warn: bool
    root_conversation_id: str
    user_id: str | None
    harness: str
    offender_session_id: str | None = None
    window_seconds: float = 0.0


@dataclass(frozen=True)
class _SessionInfo:
    root_conversation_id: str
    user_id: str | None
    harness: str
    excluded: bool


@dataclass
class _Incident:
    """The Inbox card of one root's current incident, so later steps update it in place."""

    id: str
    last_seen: float
    rank: int


_STAGE_RANK = {"warn": 0, "interrupt": 1, "escalate_stop": 2}


class BreakerActions(Protocol):
    """The server's warn, interrupt and hard-stop primitives, injectable for tests."""

    async def warn(self, session_id: str, message: str) -> bool:
        """Inject an in-band warning into an active turn; ``False`` when idle."""

    async def interrupt(self, session_id: str) -> bool:
        """Interrupt the session's active turn; ``True`` when a runner took it."""

    async def hard_stop(self, session_id: str) -> bool:
        """Stop the session and its runner; ``True`` when a runner took it."""


def tool_output_is_cancelled(item_data: Mapping[str, Any]) -> bool:
    """
    Whether a tool result represents a cancelled or interrupted call rather than a tool failure.

    Covers sibling parallel tool cancellations, user/harness interrupts, and
    breaker-induced cancellations across native harnesses.
    """
    if item_data.get("cancelled") is True or item_data.get("interrupted") is True:
        return True
    status = item_data.get("status")
    if isinstance(status, str) and status.strip().lower() in _CANCELLED_STATUSES:
        return True
    output = item_data.get("output")
    if not isinstance(output, str):
        return False
    normalized = output.strip().lower()
    if normalized.startswith("<tool_use_error>"):
        normalized = normalized.removeprefix("<tool_use_error>")
        if normalized.endswith("</tool_use_error>"):
            normalized = normalized.removesuffix("</tool_use_error>")
        normalized = normalized.strip()
    if not normalized:
        return False
    return normalized in _CANCELLED_OUTPUT_EXACT or normalized.startswith(
        _CANCELLED_OUTPUT_PREFIXES
    )


def tool_output_is_error(item_data: Mapping[str, Any]) -> bool:
    """
    Whether a tool result reports a failed call.

    :param item_data: A ``function_call_output``'s data, e.g.
        ``{"call_id": "c1", "output": "Error: file not found"}``.
    """
    if tool_output_is_cancelled(item_data):
        return False
    if item_data.get("is_error") is True:
        return True
    output = item_data.get("output")
    return isinstance(output, str) and output.lstrip()[:24].lower().startswith(
        _ERROR_OUTPUT_PREFIXES
    )


def _clamp_non_negative(value: float) -> float:
    return value if math.isfinite(value) and value > 0 else 0.0


class CircuitBreaker:
    """The breaker for one server process."""

    def __init__(
        self,
        setting: BurnRateSetting,
        *,
        conversation_store: ConversationStore,
        actions: BreakerActions,
        backend: BurnRateBackend | None = None,
        publish: Callable[[str, dict[str, Any]], None] | None = None,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        min_eval_interval_seconds: float = 1.0,
        harness_resolver: Callable[[Conversation], str | None] | None = None,
        owner_resolver: Callable[[Conversation], str | None] | None = None,
        user_settings: UserSettingsStore | None = None,
        notifier: BreakerInboxNotifier | None = None,
        ceiling: bool = False,
    ) -> None:
        self.setting = setting
        self._user_settings = user_settings
        self._notifier = notifier
        self._ceiling = ceiling
        self._hydrated: set[str] = set()
        self._scanned: set[str] = set()
        self._incidents: dict[str, _Incident] = {}
        self._store = conversation_store
        self._actions = actions
        self._clock = clock
        self._sleep = sleep
        self._publish = publish or _default_publish
        self._interval = min_eval_interval_seconds
        self._harness_resolver = harness_resolver or _default_harness
        self._owner_resolver = owner_resolver or self._default_owner
        self.backend: BurnRateBackend = backend or InMemoryBurnRateBackend(
            weights=setting.weights, clock=clock
        )
        self._lock = threading.RLock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._tasks: set[Any] = set()
        self._infos: dict[str, _SessionInfo] = {}
        self._fences: dict[str, Fence] = {}
        # Roots whose label was read and held no fence: nothing else writes one.
        self._clean_roots: set[str] = set()
        self._snoozed: dict[str, float] = {}
        # Approved per-tree budgets; roots whose label was read and held none.
        self._budgets: dict[str, TreeBudget] = {}
        self._no_budget: set[str] = set()
        # Root -> owner, known from a grant or a scan of the owner's own sessions; a budget with
        # no known owner is never listed to anyone.
        self._budget_owners: dict[str, str | None] = {}
        self._budgets_scanned: set[str] = set()
        self._last_eval: dict[tuple[str, str], float] = {}
        self._last_notice: dict[tuple[str, str, str, str], float] = {}
        self._watchdogs: dict[str, asyncio.Task[None]] = {}
        self._pending_calls: dict[str, deque[str]] = {}
        self._interrupted_calls: dict[str, deque[str]] = {}

    # -- per-user settings -----------------------------------------------

    def preferences(self, user_id: str | None) -> BreakerPreferences:
        """
        The user's saved preferences, read once and kept in memory until they are written.

        The first read per user also loads their persisted snoozes, so a snooze outlives a
        restart. An unreadable store counts as no preferences and is retried on the next call.
        """
        store = self._user_settings
        if store is None:
            return BreakerPreferences()
        try:
            prefs = store.get_circuit_breaker_preferences(user_id=user_id)
        except Exception:
            logger.warning("could not read the circuit-breaker preferences", exc_info=True)
            return BreakerPreferences()
        key = user_id or ""
        with self._lock:
            if key not in self._hydrated:
                self._hydrated.add(key)
                now = self._clock()
                for root, until in prefs.snoozes.items():
                    if until > now:
                        self._snoozed.setdefault(root, until)
        return prefs

    def effective_for(self, user_id: str | None) -> EffectiveBreaker:
        """The server's setting merged with the user's preferences (and the ceiling)."""
        return resolve_effective(self.setting, self.preferences(user_id), ceiling=self._ceiling)

    @property
    def ceiling(self) -> bool:
        """Whether users may only tighten the server's limits."""
        return self._ceiling

    def reconfigure(self, setting: BurnRateSetting, *, ceiling: bool) -> None:
        """
        Apply a changed server setting to the running breaker, without a restart.

        Fences, snoozes and what the breaker has seen are kept; the next evaluation, and the
        settings and status routes, use the new setting.
        """
        with self._lock:
            self.setting = setting
            self._ceiling = ceiling

    # -- wiring ---------------------------------------------------------

    def attach_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        """Remember the server's event loop, for trips detected on a worker thread."""
        self._loop = loop

    async def drain(self, *, watchdogs: bool = False) -> None:
        """Wait for every scheduled cut (and, with ``watchdogs``, every watchdog) to finish."""
        while any(not task.done() for task in self._task_list()) or (
            watchdogs and any(not task.done() for task in list(self._watchdogs.values()))
        ):
            await asyncio.sleep(0.001)

    def _task_list(self) -> list[Any]:
        with self._lock:
            return list(self._tasks)

    def _default_owner(self, conv: Conversation) -> str | None:
        from omnigent.server.harness_telemetry import session_owner

        return session_owner(conv, self._store)

    # -- ingestion (hot path, in memory) ---------------------------------

    def observe_usage(
        self,
        conv: Conversation,
        *,
        usd: float,
        input_tokens: int,
        output_tokens: int,
        cache_read_tokens: int,
        cache_write_tokens: int,
        model: str | None,
    ) -> None:
        """
        Record one usage growth and evaluate the session's tree and its owner's fleet.

        :param conv: The session the usage belongs to.
        :param usd: Priced spend of this growth (``max(display, policy)`` delta).
        :param input_tokens: Uncached input tokens of this growth.
        :param output_tokens: Output tokens of this growth.
        :param cache_read_tokens: Cache-read tokens of this growth.
        :param cache_write_tokens: Cache-creation tokens of this growth.
        :param model: Model the growth is attributed to.
        """
        info = self._info(conv)
        if info is None:
            return
        self.backend.record_usage(
            UsageSample(
                session_id=conv.id,
                root_conversation_id=info.root_conversation_id,
                user_id=info.user_id,
                harness=info.harness,
                model=model or "unknown",
                usd=_clamp_non_negative(usd),
                input_tokens=int(_clamp_non_negative(input_tokens)),
                output_tokens=int(_clamp_non_negative(output_tokens)),
                cache_read_tokens=int(_clamp_non_negative(cache_read_tokens)),
                cache_write_tokens=int(_clamp_non_negative(cache_write_tokens)),
            )
        )
        self._evaluate(info)

    def observe_rate_limits(self, conv: Conversation, rate_limits: Mapping[str, Any]) -> None:
        """Record a subscription-window report (``primary`` / ``secondary``)."""
        info = self._info(conv)
        if info is None or info.user_id is None:
            return
        limit_id = str(rate_limits.get("limit_id"))
        for window in ("primary", "secondary"):
            snapshot = rate_limits.get(window)
            if not isinstance(snapshot, Mapping):
                continue
            used = snapshot.get("used_percent")
            if isinstance(used, bool) or not isinstance(used, (int, float)):
                continue
            resets_at = snapshot.get("resets_at")
            self.backend.record_rate_limit(
                RateLimitSample(
                    user_id=info.user_id,
                    limit_id=limit_id,
                    window=window,
                    used_percent=float(used),
                    resets_at=float(resets_at) if isinstance(resets_at, (int, float)) else None,
                )
            )
        self._evaluate(info)

    def knows(self, session_id: str) -> bool:
        """Whether the session's owner and harness are already resolved (no lookup needed)."""
        with self._lock:
            return session_id in self._infos

    def _info_for_id(self, session_id: str) -> _SessionInfo | None:
        with self._lock:
            known = self._infos.get(session_id)
        if known is not None:
            return None if known.excluded else known
        conv = self._store.get_conversation(session_id)
        return self._info(conv) if conv is not None else None

    def mark_session_interrupted(self, session_id: str) -> None:
        """Mark currently in-flight tool calls as interrupted so their abort errors are ignored."""
        with self._lock:
            pending = self._pending_calls.pop(session_id, None)
            if not pending:
                return
            interrupted = self._interrupted_calls.get(session_id)
            if interrupted is None:
                if len(self._interrupted_calls) >= _SESSION_INFO_CACHE_MAX:
                    self._interrupted_calls.pop(next(iter(self._interrupted_calls)), None)
                interrupted = self._interrupted_calls[session_id] = deque(
                    maxlen=_PENDING_CALLS_PER_SESSION_MAX
                )
            for call_id in pending:
                if call_id not in interrupted:
                    interrupted.append(call_id)

    def observe_tool_call(
        self, session_id: str, tool_name: str, arguments: Any, call_id: str | None
    ) -> None:
        """Track a tool call for the retry-loop heuristic."""
        info = self._info_for_id(session_id)
        if info is None:
            return
        if call_id is not None:
            with self._lock:
                pending = self._pending_calls.get(session_id)
                if pending is None:
                    if len(self._pending_calls) >= _SESSION_INFO_CACHE_MAX:
                        self._pending_calls.pop(next(iter(self._pending_calls)), None)
                    pending = self._pending_calls[session_id] = deque(
                        maxlen=_PENDING_CALLS_PER_SESSION_MAX
                    )
                if call_id not in pending:
                    pending.append(call_id)
        self.backend.record_tool_call(
            ToolCallSample(
                session_id=session_id,
                root_conversation_id=info.root_conversation_id,
                tool_name=tool_name,
                args_hash=hash_tool_arguments(arguments),
                call_id=call_id,
                args_summary=summarize_tool_arguments(arguments),
                is_wait_poll=is_wait_poll(tool_name, arguments),
            )
        )
        self._evaluate(info)

    def observe_tool_result(
        self,
        session_id: str,
        call_id: str | None,
        is_error: bool,
        *,
        cancelled: bool = False,
        output: Any = None,
    ) -> None:
        """Set the outcome of a tracked tool call."""
        info = self._info_for_id(session_id)
        if info is None or call_id is None:
            return
        was_interrupted = False
        with self._lock:
            pending = self._pending_calls.get(session_id)
            if pending is not None and call_id in pending:
                pending.remove(call_id)
                if not pending:
                    self._pending_calls.pop(session_id, None)
            interrupted = self._interrupted_calls.get(session_id)
            if interrupted is not None and call_id in interrupted:
                interrupted.remove(call_id)
                was_interrupted = True
                if not interrupted:
                    self._interrupted_calls.pop(session_id, None)
        if cancelled or (was_interrupted and is_error):
            cancelled = True
            is_error = False
        output_hash = None if (cancelled or output is None) else hash_tool_output(output)
        self.backend.record_tool_call(
            ToolCallSample(
                session_id=session_id,
                root_conversation_id=info.root_conversation_id,
                tool_name="",
                args_hash="",
                call_id=call_id,
                is_error=is_error,
                cancelled=cancelled,
                output_hash=output_hash,
            )
        )
        self._evaluate(info)

    def _info(self, conv: Conversation) -> _SessionInfo | None:
        """Resolve a session's owner, harness and exclusion once; ``None`` when excluded."""
        with self._lock:
            info = self._infos.get(conv.id)
        if info is None:
            owner = self._owner_resolver(conv)
            info = _SessionInfo(
                root_conversation_id=conv.root_conversation_id,
                user_id=owner,
                harness=self._harness_resolver(conv) or "unknown",
                excluded=self._is_excluded(conv, owner),
            )
            with self._lock:
                if conv.id not in self._infos and len(self._infos) >= _SESSION_INFO_CACHE_MAX:
                    self._infos.pop(next(iter(self._infos)), None)
                info = self._infos.setdefault(conv.id, info)
        return None if info.excluded else info

    def _is_excluded(self, conv: Conversation, owner: str | None) -> bool:
        setting = self.setting

        def hit(candidate: Conversation, candidate_owner: str | None) -> bool:
            labels = candidate.labels or {}
            return (
                (candidate_owner is not None and candidate_owner in setting.exclude_users)
                or (
                    candidate.project_id is not None
                    and candidate.project_id in setting.exclude_projects
                )
                or any(labels.get(key) == value for key, value in setting.exclude_labels)
            )

        if hit(conv, owner):
            return True
        if (
            conv.root_conversation_id != conv.id
            and setting.exclude_labels | setting.exclude_projects
        ):
            root = self._store.get_conversation(conv.root_conversation_id)
            return root is not None and hit(root, owner)
        return False

    # -- evaluation -----------------------------------------------------

    def _due(self, scope: str, key: str) -> bool:
        now = self._clock()
        with self._lock:
            if now - self._last_eval.get((scope, key), -math.inf) < self._interval:
                return False
            self._last_eval[(scope, key)] = now
            if len(self._last_eval) > _SESSION_INFO_CACHE_MAX:
                self._last_eval.clear()
        return True

    def _evaluate(self, info: _SessionInfo) -> None:
        trips: list[_Trip] = []
        try:
            if self._due("session", info.root_conversation_id):
                trips.extend(self._session_trips(info))
            if info.user_id is not None and self._due("user", info.user_id):
                trips.extend(self._user_trips(info))
        except Exception:
            logger.warning("burn-rate evaluation failed", exc_info=True)
            return
        for trip in trips:
            try:
                self._handle(trip)
            except Exception:
                logger.warning("burn-rate trip handling failed", exc_info=True)

    def _levels(
        self, thresholds: ScopeThresholds, values: Mapping[str, float]
    ) -> list[tuple[Signal, float, float]]:
        levels: list[tuple[Signal, float, float]] = []
        for name, limit in (
            ("usd", thresholds.usd),
            ("weighted_tokens", thresholds.weighted_tokens),
            ("raw_tokens", thresholds.raw_tokens),
            ("quota_velocity", thresholds.quota_velocity_percent),
        ):
            if limit is not None and limit > 0 and name in values:
                levels.append((name, values[name], limit))  # type: ignore[arg-type]
        return levels

    def _pick(
        self,
        levels: list[tuple[Signal, float, float]],
        warn_levels: Mapping[str, float],
        *,
        scope: Scope,
        info: _SessionInfo,
        offender: str | None,
        window: float,
    ) -> list[_Trip]:
        """The strongest tripped signal, else the strongest warning."""
        best_trip = best_warn = None
        for signal, value, limit in levels:
            ratio = value / limit
            if ratio >= 1 and (best_trip is None or ratio > best_trip[0]):
                best_trip = (ratio, signal, value, limit)
            warn_at = warn_levels.get(signal, limit * self.setting.warn_ratio)
            if (
                ratio < 1
                and value >= warn_at > 0
                and (best_warn is None or value / warn_at > best_warn[0])
            ):
                best_warn = (value / warn_at, signal, value, limit)
        chosen = best_trip or best_warn
        if chosen is None:
            return []
        _, signal, value, limit = chosen
        return [
            _Trip(
                scope=scope,
                signal=signal,
                value=value,
                threshold=limit,
                warn=best_trip is None,
                root_conversation_id=info.root_conversation_id,
                user_id=info.user_id,
                harness=info.harness,
                offender_session_id=offender,
                window_seconds=window,
            )
        ]

    def _session_trips(self, info: _SessionInfo) -> list[_Trip]:
        setting = self.setting
        snap = self.backend.snapshot_session(
            info.root_conversation_id, setting.window_seconds, setting.retry.window_seconds
        )
        if snap is None:
            return []
        usage_metrics.record_burn_rate(
            scope="session",
            harness=info.harness,
            user=info.user_id,
            window_minutes=setting.window_seconds / 60,
            weighted_tokens=snap.weighted_tokens,
            raw_tokens=snap.raw_tokens,
            usd=snap.usd,
        )
        levels = self._levels(
            apply_budget(
                self.effective_for(info.user_id).session,
                self.budget_for_root(info.root_conversation_id),
                self._clock(),
            ),
            {
                "usd": snap.usd,
                "weighted_tokens": snap.weighted_tokens,
                "raw_tokens": snap.raw_tokens,
            },
        )
        trips = self._pick(
            levels, {}, scope="session", info=info, offender=None, window=setting.window_seconds
        )
        retry = self._retry_trip(info, snap)
        if retry is not None and (not trips or (trips[0].warn and not retry.warn)):
            trips = [retry]
        return trips

    def _retry_trip(self, info: _SessionInfo, snap: SessionBurnSnapshot) -> _Trip | None:
        retry = self.setting.retry
        ratio = self.setting.warn_ratio
        candidates = (
            (snap.retry.identical_calls, retry.identical_calls, snap.retry.session_id),
            (snap.retry.consecutive_errors, retry.consecutive_errors, snap.retry.error_session_id),
        )
        best: tuple[float, float, int, str | None] | None = None
        for value, limit, session in candidates:
            if value <= 0:
                continue
            score = value / limit
            if value >= limit or value >= max(1, math.ceil(limit * ratio)):
                if best is None or score > best[0]:
                    best = (score, value, limit, session)
        if best is None:
            return None
        score, value, limit, session = best
        return _Trip(
            scope="session",
            signal="retry_loop",
            value=float(value),
            threshold=float(limit),
            warn=score < 1,
            root_conversation_id=info.root_conversation_id,
            user_id=info.user_id,
            harness=info.harness,
            offender_session_id=session,
            window_seconds=retry_window(self.setting),
        )

    def _user_trips(self, info: _SessionInfo) -> list[_Trip]:
        setting = self.setting
        assert info.user_id is not None
        snap = self.backend.snapshot_user(info.user_id, setting.window_seconds)
        if snap is None:
            return []
        usage_metrics.record_burn_rate(
            scope="user",
            harness=None,
            user=info.user_id,
            window_minutes=setting.window_seconds / 60,
            weighted_tokens=snap.weighted_tokens,
            raw_tokens=snap.raw_tokens,
            usd=snap.usd,
        )
        user_thresholds = self.effective_for(info.user_id).user
        levels = self._levels(
            user_thresholds,
            {
                "usd": snap.usd,
                "weighted_tokens": snap.weighted_tokens,
                "raw_tokens": snap.raw_tokens,
                "quota_velocity": snap.quota_velocity_percent,
            },
        )
        warn_levels = {}
        if user_thresholds.quota_velocity_warn_percent is not None:
            warn_levels["quota_velocity"] = user_thresholds.quota_velocity_warn_percent
        return self._pick(
            levels,
            warn_levels,
            scope="user",
            info=info,
            offender=None,
            window=setting.window_seconds,
        )

    # -- acting on a trip ------------------------------------------------

    def _handle(self, trip: _Trip) -> None:
        now = self._clock()
        mode = self.effective_for(trip.user_id).mode
        notice_key = (
            trip.scope,
            trip.root_conversation_id if trip.scope == "session" else trip.user_id or "",
            trip.signal,
            "warn" if trip.warn else "trip",
        )
        with self._lock:
            if trip.scope == "session" and self._snoozed.get(trip.root_conversation_id, 0.0) > now:
                return
            last = self._last_notice.get(notice_key, -math.inf)
            if now - last < self.setting.window_seconds:
                return
            if (
                trip.scope == "session"
                and not trip.warn
                and mode is BreakerMode.ENFORCE
                and self._fence_in_memory(trip.root_conversation_id)
            ):
                return
            if trip.warn or mode is BreakerMode.AUDIT:
                self._last_notice[notice_key] = now
        mode_name = "audit" if mode is BreakerMode.AUDIT else "enforce"
        if trip.warn:
            usage_metrics.record_circuit_breaker_event(
                action="warn", signal=trip.signal, scope=trip.scope, mode=mode_name
            )
            logger.warning("burn-rate warning: %s", _describe(trip))
            if (
                mode is BreakerMode.ENFORCE
                and self.fence_in_memory(trip.root_conversation_id) is None
            ):
                targets = self._select_warn_targets(trip)
                if self._spawn(self._warn(trip, targets)):
                    self._post_card("warn", trip, trip.root_conversation_id, mode_name)
                    return
            self._emit(trip.root_conversation_id, "warn", trip, mode_name, targets=[])
            self._post_card("warn", trip, trip.root_conversation_id, mode_name)
            return
        if mode is BreakerMode.AUDIT:
            usage_metrics.record_circuit_breaker_event(
                action="audit_trip", signal=trip.signal, scope=trip.scope, mode="audit"
            )
            logger.warning("burn-rate trip (audit, not enforced): %s", _describe(trip))
            return
        if self._enforce(trip):
            with self._lock:
                self._last_notice[notice_key] = now

    def _enforce(self, trip: _Trip) -> bool:
        """Install the fence in memory now, then cut on the event loop; whether it cut."""
        now = self._clock()
        roots, sessions = self._select_targets(trip)
        if not roots:
            return False
        fences = {
            root: Fence(
                root_conversation_id=root,
                scope=trip.scope,
                signal=trip.signal,
                tripped_at=now,
                expires_at=now + self.setting.fence_ttl_seconds,
                value=trip.value,
                threshold=trip.threshold,
                window_seconds=trip.window_seconds,
                offender_session_id=trip.offender_session_id,
            )
            for root in roots
        }
        with self._lock:
            self._fences.update(fences)
            self._clean_roots.difference_update(fences)
        logger.error("burn-rate circuit breaker tripped: %s", _describe(trip))
        self._spawn(self._cut(trip, fences, sessions))
        return True

    def _select_warn_targets(self, trip: _Trip) -> list[str]:
        """Active or offending sessions under the triggering root to warn in-band."""
        setting = self.setting
        snap = self.backend.snapshot_session(
            trip.root_conversation_id, setting.window_seconds, setting.retry.window_seconds
        )
        targets: list[str] = []
        if trip.offender_session_id:
            targets.append(trip.offender_session_id)
        if snap is not None:
            for sid in snap.active_session_ids:
                if sid not in targets:
                    targets.append(sid)
        if not targets:
            targets.append(trip.root_conversation_id)
        return targets

    async def _warn(self, trip: _Trip, targets: list[str]) -> None:
        """Inject a warning into active session(s) and emit the warn event."""
        warn_action: Callable[[str, str], Awaitable[bool]] | None = getattr(
            self._actions, "warn", None
        )
        delivered: list[str] = []
        if callable(warn_action) and targets:
            message = _warn_message(trip, self.effective_for(trip.user_id).warn_prompt)

            async def deliver(session_id: str) -> bool:
                return bool(await warn_action(session_id, message))

            results = await asyncio.gather(*(self._safely(deliver, sid) for sid in targets))
            delivered = [sid for sid, ok in zip(targets, results, strict=True) if ok]
        self._emit(trip.root_conversation_id, "warn", trip, "enforce", targets=delivered)

    def _select_targets(self, trip: _Trip) -> tuple[list[str], dict[str, list[str]]]:
        """Roots to fence and the sessions to interrupt under each."""
        setting = self.setting
        if trip.scope == "session":
            snap = self.backend.snapshot_session(
                trip.root_conversation_id, setting.window_seconds, setting.retry.window_seconds
            )
            sessions = list(snap.active_session_ids) if snap else []
            for extra in (trip.offender_session_id, trip.root_conversation_id):
                if extra and extra not in sessions:
                    sessions.append(extra)
            return [trip.root_conversation_id], {trip.root_conversation_id: sessions}
        assert trip.user_id is not None
        user = self.backend.snapshot_user(trip.user_id, setting.window_seconds)
        with self._lock:
            now = self._clock()
            fenced = {
                root
                for root in (user.roots if user else ())
                if self._fence_in_memory(root.root_conversation_id)
                or self._snoozed.get(root.root_conversation_id, 0.0) > now
            }
        # Roots already fenced or snoozed are skipped; only the rest can still be chosen.
        roots = [root for root in (user.roots if user else ()) if root not in fenced]
        chosen = _roots_to_cut(trip, roots, setting.warn_ratio)
        out: dict[str, list[str]] = {}
        for burn in chosen:
            sessions = list(burn.session_ids)
            if burn.root_conversation_id not in sessions:
                sessions.append(burn.root_conversation_id)
            out[burn.root_conversation_id] = sessions
        return list(out), out

    async def _cut(
        self, trip: _Trip, fences: dict[str, Fence], sessions: dict[str, list[str]]
    ) -> None:
        """Persist each fence, interrupt its sessions (tier 1) and arm the watchdog."""
        for root, fence in fences.items():
            try:
                await asyncio.to_thread(
                    self._store.set_labels, root, {FENCE_LABEL_KEY: fence.to_label()}
                )
            except Exception:
                logger.warning("could not persist the burn-rate fence on %s", root, exc_info=True)
        for root, targets in sessions.items():
            for sid in targets:
                self.mark_session_interrupted(sid)
            results = await asyncio.gather(
                *(self._safely(self._actions.interrupt, sid) for sid in targets)
            )
            delivered = [sid for sid, ok in zip(targets, results, strict=True) if ok]
            usage_metrics.record_circuit_breaker_event(
                action="interrupt", signal=trip.signal, scope=trip.scope, mode="enforce"
            )
            self._emit(root, "interrupt", trip, "enforce", targets=delivered or targets)
            self._post_card("interrupt", trip, root, "enforce")
            watermark = self.backend.snapshot_session(
                root, self.setting.window_seconds, self.setting.retry.window_seconds
            )
            previous = self._watchdogs.get(root)
            if previous is not None and not previous.done():
                previous.cancel()
            self._watchdogs[root] = asyncio.ensure_future(
                self._watch(trip, root, targets, watermark)
            )

    async def _watch(
        self,
        trip: _Trip,
        root: str,
        targets: list[str],
        at_interrupt: SessionBurnSnapshot | None,
    ) -> None:
        """Tier 2: hard-stop the tree when the burn keeps climbing after the settle window."""
        setting = self.setting
        await self._sleep(setting.settle_seconds)
        settled = (
            self.backend.snapshot_session(
                root, setting.window_seconds, setting.retry.window_seconds
            )
            or at_interrupt
        )
        await self._sleep(max(0.0, setting.escalation_grace_seconds - setting.settle_seconds))
        if self.fence_in_memory(root) is None:
            return  # resumed meanwhile
        now = self.backend.snapshot_session(
            root, setting.window_seconds, setting.retry.window_seconds
        )
        if now is None or settled is None or not _climbed(settled, now):
            logger.info("burn-rate watchdog: burn stopped after interrupt on %s", root)
            return
        await self._escalate(trip, root, [*targets, *now.active_session_ids])

    async def _escalate(self, trip: _Trip, root: str, targets: list[str]) -> None:
        """Tier 2: hard-stop the tree, count it, tell the session and the owner's Inbox."""
        stop_targets = list(dict.fromkeys(targets))
        for sid in stop_targets:
            self.mark_session_interrupted(sid)
        await asyncio.gather(*(self._safely(self._actions.hard_stop, sid) for sid in stop_targets))
        usage_metrics.record_circuit_breaker_event(
            action="escalate_stop", signal=trip.signal, scope=trip.scope, mode="enforce"
        )
        logger.error("burn-rate circuit breaker escalated to stop on %s", root)
        self._emit(root, "escalate_stop", trip, "enforce", targets=stop_targets)
        self._post_card("escalate_stop", trip, root, "enforce")

    async def escalate_now(self, root_conversation_id: str) -> bool:
        """
        Hard-stop a fenced session's tree now, without waiting for the watchdog (the owner's call).

        :param root_conversation_id: The fenced root session.
        :returns: ``False`` when the root has no active fence, so there is nothing to escalate.
        """
        fence = await asyncio.to_thread(self.fence_for_root, root_conversation_id)
        if fence is None:
            return False
        watchdog = self._watchdogs.pop(root_conversation_id, None)
        if watchdog is not None and not watchdog.done():
            watchdog.cancel()
        info = await asyncio.to_thread(self._info_for_id, root_conversation_id)
        snap = self.backend.snapshot_session(
            root_conversation_id, self.setting.window_seconds, self.setting.retry.window_seconds
        )
        trip = _Trip(
            scope=fence.scope,
            signal=fence.signal,  # type: ignore[arg-type]
            value=fence.value,
            threshold=fence.threshold,
            warn=False,
            root_conversation_id=root_conversation_id,
            user_id=info.user_id if info else None,
            harness=info.harness if info else "unknown",
            offender_session_id=fence.offender_session_id,
            window_seconds=fence.window_seconds,
        )
        targets = [*(snap.active_session_ids if snap else ()), root_conversation_id]
        if fence.offender_session_id:
            targets.append(fence.offender_session_id)
        await self._escalate(trip, root_conversation_id, targets)
        return True

    @staticmethod
    async def _safely(action: Callable[[str], Awaitable[bool]], session_id: str) -> bool:
        try:
            return await action(session_id)
        except Exception:
            logger.warning(
                "circuit-breaker action failed for %s",
                session_id,
                exc_info=True,
                extra={"session_id": session_id},
            )
            return False

    def _emit(
        self,
        root: str,
        action: str,
        trip: _Trip | None,
        mode: str,
        *,
        targets: list[str],
        reason: str | None = None,
    ) -> None:
        recent: list[dict[str, Any]] | None = None
        snap = self.backend.snapshot_session(
            root, self.setting.window_seconds, self.setting.retry.window_seconds
        )
        if snap is not None:
            recent = [
                {
                    "tool": rec.tool_name,
                    "is_error": bool(rec.is_error),
                    **({"args": rec.args_summary} if rec.args_summary else {}),
                }
                for rec in snap.recent_tool_calls
            ]
        payload: dict[str, Any] = {
            "type": "session.circuit_breaker",
            "conversation_id": root,
            "action": action,
            "scope": trip.scope if trip else "session",
            "signal": trip.signal if trip else "",
            "mode": mode,
            "reason": reason or (_describe(trip) if trip else ""),
            "value": trip.value if trip else None,
            "threshold": trip.threshold if trip else None,
            "window_seconds": trip.window_seconds if trip else None,
            "target_session_ids": targets or None,
            "recent_tool_calls": recent or None,
        }
        try:
            self._publish(root, {k: v for k, v in payload.items() if v is not None})
        except Exception:
            logger.warning(
                "could not publish the circuit-breaker event for %s", root, exc_info=True
            )

    # -- the owner's Inbox card ------------------------------------------

    def _incident_for(self, root: str, action: str) -> str | None:
        """The incident id of this step, or ``None`` when the card must not go back a stage."""
        now = self._clock()
        rank = _STAGE_RANK[action]
        with self._lock:
            incident = self._incidents.get(root)
            if incident is None or now - incident.last_seen > self.setting.fence_ttl_seconds:
                incident = _Incident(id=str(int(now)), last_seen=now, rank=rank)
                self._incidents[root] = incident
                return incident.id
            incident.last_seen = now
            if rank < incident.rank:
                return None
            incident.rank = rank
            return incident.id

    def _post_card(self, action: str, trip: _Trip, root: str, mode: str) -> None:
        """Queue the Inbox card (or its update) for a breaker step; a no-op without an Inbox."""
        notifier = self._notifier
        if notifier is None or self.setting.mode is BreakerMode.OFF:
            return
        incident_id = self._incident_for(root, action)
        if incident_id is None:
            return
        snap = self.backend.snapshot_session(
            root, self.setting.window_seconds, self.setting.retry.window_seconds
        )
        alert = BreakerAlert(
            root_conversation_id=root,
            owner=trip.user_id,
            action=action,
            incident_id=incident_id,
            scope=trip.scope,
            signal=trip.signal,
            mode=mode,
            value=trip.value,
            threshold=trip.threshold,
            window_seconds=trip.window_seconds,
            harness=trip.harness,
            contributors=tuple(
                AlertContributor(c.session_id, c.usd, c.weighted_tokens)
                for c in (snap.contributors if snap and trip.scope == "session" else ())
            ),
            tool_calls=tuple(
                AlertToolCall(
                    rec.tool_name,
                    rec.args_summary,
                    "pending" if rec.is_error is None else ("error" if rec.is_error else "ok"),
                )
                for rec in (snap.recent_tool_calls if snap else ())
            ),
        )

        async def post() -> None:
            await asyncio.to_thread(notifier.notify, alert)

        self._spawn(post())

    async def _resolve_card(self, root: str, owner: str | None) -> None:
        with self._lock:
            incident = self._incidents.pop(root, None)
        if self._notifier is not None and incident is not None:
            await asyncio.to_thread(self._notifier.resolve, root, incident.id, owner)

    def _spawn(self, coroutine: Coroutine[Any, Any, None]) -> bool:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            loop = self._loop
            if loop is None or not loop.is_running():
                coroutine.close()
                logger.error("circuit breaker has no event loop to run a task on; skipping it")
                return False
            future = asyncio.run_coroutine_threadsafe(coroutine, loop)
            with self._lock:
                self._tasks.add(future)
            future.add_done_callback(self._task_done)
            return True
        task = asyncio.ensure_future(coroutine)
        with self._lock:
            self._tasks.add(task)
        task.add_done_callback(self._task_done)
        return True

    def _task_done(self, task: Any) -> None:
        with self._lock:
            self._tasks.discard(task)
        try:
            task.result()
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.warning("circuit-breaker task failed", exc_info=True)

    # -- fences -----------------------------------------------------------

    def _fence_in_memory(self, root: str) -> Fence | None:
        fence = self._fences.get(root)
        if fence is not None and fence.expires_at <= self._clock():
            self._fences.pop(root, None)
            return None
        return fence

    def fence_in_memory(self, root: str) -> Fence | None:
        """The active fence of a root session held in memory (no database read)."""
        with self._lock:
            return self._fence_in_memory(root)

    def fence_for(self, conv: Conversation) -> Fence | None:
        """
        The active fence on ``conv``'s spawn tree, or ``None``.

        The first look at a root reads its label once (so a fence survives a restart);
        later looks are in memory because only this process writes fences.
        """
        root = conv.root_conversation_id
        with self._lock:
            fence = self._fence_in_memory(root)
            if fence is not None:
                return fence
            if root in self._clean_roots:
                return None
        labels = conv.labels if conv.id == root else None
        if labels is None:
            root_conv = self._store.get_conversation(root)
            labels = (root_conv.labels if root_conv else None) or {}
        fence = Fence.from_label(root, (labels or {}).get(FENCE_LABEL_KEY))
        with self._lock:
            if fence is None or fence.expires_at <= self._clock():
                self._clean_roots.add(root)
                return None
            self._fences[root] = fence
        return fence

    def fence_for_root(self, root_conversation_id: str) -> Fence | None:
        """``fence_for`` for a caller holding only the root session id (the policy engine)."""
        with self._lock:
            fence = self._fence_in_memory(root_conversation_id)
            if fence is not None or root_conversation_id in self._clean_roots:
                return fence
        root_conv = self._store.get_conversation(root_conversation_id)
        return self.fence_for(root_conv) if root_conv is not None else None

    def deny_reason(self, fence: Fence) -> str:
        """The message shown wherever a fence refuses something."""
        return (
            "The burn-rate circuit breaker fenced this session: "
            f"{fence.reason}. It stays blocked until it is resumed or the fence expires."
        )

    async def resume(
        self,
        root_conversation_id: str,
        *,
        snooze_seconds: float = 0.0,
        owner: str | None = None,
    ) -> bool:
        """
        Lift a root session's fence and optionally snooze new trips on it.

        The snooze is also saved in the owner's preferences, so it outlives a restart, and
        the incident's Inbox card is marked done.

        :param root_conversation_id: The fenced root session.
        :param snooze_seconds: How long trips on this root are ignored afterwards.
        :param owner: The session's owner, whose preferences keep the snooze.
        :returns: Whether a fence was lifted.
        """
        until: float | None = None
        with self._lock:
            had = self._fences.pop(root_conversation_id, None) is not None
            self._clean_roots.add(root_conversation_id)
            self._last_notice = {
                key: ts for key, ts in self._last_notice.items() if key[1] != root_conversation_id
            }
            if snooze_seconds > 0:
                until = self._clock() + snooze_seconds
                self._snoozed[root_conversation_id] = until
        watchdog = self._watchdogs.pop(root_conversation_id, None)
        if watchdog is not None and not watchdog.done():
            watchdog.cancel()
        try:
            await asyncio.to_thread(
                self._store.delete_label, root_conversation_id, FENCE_LABEL_KEY
            )
        except Exception:
            logger.warning(
                "could not clear the fence label on %s", root_conversation_id, exc_info=True
            )
        if until is not None:
            await self._store_snooze(owner, root_conversation_id, until)
        usage_metrics.record_circuit_breaker_event(
            action="resume", signal="", scope="session", mode="enforce"
        )
        self._emit(root_conversation_id, "resume", None, "enforce", targets=[], reason="Resumed")
        await self._resolve_card(root_conversation_id, owner)
        from omnigent.server import idle_queue

        idle_queue.notify_fence_lifted()
        return had

    # -- per-tree budgets -----------------------------------------------

    def budget_for_root(self, root: str) -> TreeBudget | None:
        """
        The active approved budget of a spawn tree, or ``None``.

        The first look at a root reads its label once (so a budget survives a restart); later
        looks are in memory because only this process writes budgets.
        """
        now = self._clock()
        with self._lock:
            budget = self._budgets.get(root)
            if budget is not None:
                if budget.active(now):
                    return budget
                self._budgets.pop(root, None)
                return None
            if root in self._no_budget:
                return None
        try:
            root_conv = self._store.get_conversation(root)
        except Exception:
            logger.warning("could not read the burn-rate budget of %s", root, exc_info=True)
            return None
        labels = (root_conv.labels if root_conv else None) or {}
        budget = TreeBudget.from_label(root, labels.get(BUDGET_LABEL_KEY))
        with self._lock:
            if budget is None or not budget.active(now):
                self._no_budget.add(root)
                return None
            self._budgets[root] = budget
        return budget

    def budgets_for(self, user_id: str | None) -> list[TreeBudget]:
        """The active budgets on the user's sessions the breaker knows, newest first."""
        self._scan_persisted_budgets(user_id)
        now = self._clock()
        with self._lock:
            held = [b for b in self._budgets.values() if b.active(now)]
            owners = dict(self._budget_owners)
        out = []
        for budget in held:
            root = budget.root_conversation_id
            info = self._info_for_id(root)
            if info is not None:
                owner, known = info.user_id, True
            else:
                owner, known = owners.get(root), root in owners
            # Fail closed: a budget whose owner is unknown (an excluded or deleted session) is
            # listed to no one.
            if known and owner == user_id:
                out.append(budget)
        return sorted(out, key=lambda b: b.granted_at, reverse=True)

    def _scan_persisted_budgets(self, user_id: str | None) -> None:
        """Load the user's budgets that survived a restart; once per user and process."""
        key = user_id or ""
        with self._lock:
            if key in self._budgets_scanned:
                return
            self._budgets_scanned.add(key)
        try:
            sessions = self._store.list_conversations(
                limit=200,
                owned_by=user_id,
                updated_after=int(self._clock() - MAX_BUDGET_TTL_SECONDS),
            )
            now = self._clock()
            for conv in sessions.data:
                if BUDGET_LABEL_KEY not in (conv.labels or {}):
                    continue
                budget = TreeBudget.from_label(conv.id, conv.labels[BUDGET_LABEL_KEY])
                if budget is not None and budget.active(now):
                    with self._lock:
                        self._budgets.setdefault(conv.id, budget)
                        self._no_budget.discard(conv.id)
                        self._budget_owners.setdefault(conv.id, user_id)
        except Exception:
            logger.warning("could not look for persisted burn-rate budgets", exc_info=True)
            with self._lock:
                self._budgets_scanned.discard(key)

    def base_session_usd(self, user_id: str | None) -> float | None:
        """The session-scope USD limit that applies to a user's trees before any budget."""
        return self.effective_for(user_id).session.usd

    async def grant_budget(
        self,
        root: str,
        *,
        owner: str | None,
        granted_by: str,
        limit_usd: float | None = None,
        multiplier: float | None = None,
        exempt: bool = False,
        ttl_seconds: float,
    ) -> TreeBudget:
        """
        Approve a budget on a spawn tree. Callers must already have checked the caller is the
        owner and not an agent (the routes do); this is the only writer of the budget.

        :param owner: The session's owner, whose own limits are the base.
        :param granted_by: Who approved it, kept in the label and the audit event.
        :raises BudgetError: When the request is invalid or beyond the caps.
        """
        now = self._clock()
        budget = build_budget(
            root,
            base_usd=self.base_session_usd(owner),
            limit_usd=limit_usd,
            multiplier=multiplier,
            exempt=exempt,
            ttl_seconds=ttl_seconds,
            granted_by=granted_by,
            now=now,
        )
        await asyncio.to_thread(
            self._store.set_labels, root, {BUDGET_LABEL_KEY: budget.to_label()}
        )
        with self._lock:
            self._budgets[root] = budget
            self._budget_owners[root] = owner
            self._no_budget.discard(root)
        self._record_budget("budget_grant", root, budget, f"Budget granted by {granted_by}")
        return budget

    async def revoke_budget(self, root: str, *, revoked_by: str) -> bool:
        """End a tree's budget now; ``True`` when one was active."""
        had = self.budget_for_root(root) is not None
        with self._lock:
            budget = self._budgets.pop(root, None)
            self._no_budget.add(root)
        try:
            await asyncio.to_thread(self._store.delete_label, root, BUDGET_LABEL_KEY)
        except Exception:
            logger.warning("could not clear the budget label on %s", root, exc_info=True)
        if had:
            self._record_budget("budget_revoke", root, budget, f"Budget revoked by {revoked_by}")
        return had

    def _record_budget(
        self, action: str, root: str, budget: TreeBudget | None, headline: str
    ) -> None:
        """Count, log and publish a budget change: the audit trail of who raised what."""
        usage_metrics.record_circuit_breaker_event(
            action=action, signal="usd", scope="session", mode="enforce"
        )
        detail = budget.describe() if budget else ""
        until = (
            f" until {time.strftime('%H:%M', time.localtime(budget.expires_at))}"
            if (budget and action == "budget_grant")
            else ""
        )
        reason = f"{headline}: {detail}{until}" if detail else headline
        logger.warning("burn-rate budget on %s: %s", root, reason)
        self._emit(root, action, None, "enforce", targets=[], reason=reason)

    async def _store_snooze(self, owner: str | None, root: str, until: float | None) -> None:
        """Keep (or, with ``None``, drop) a snooze in the owner's preferences."""
        store = self._user_settings
        if store is None:
            return
        now = self._clock()

        def change(prefs: BreakerPreferences) -> BreakerPreferences:
            return (
                prefs.without_snooze(root)
                if until is None
                else prefs.with_snooze(root, until, now=now)
            )

        try:
            await asyncio.to_thread(
                store.update_circuit_breaker_preferences, change, user_id=owner
            )
        except Exception:
            logger.warning("could not save the snooze on %s", root, exc_info=True)

    async def clear_snooze(self, root_conversation_id: str, *, owner: str | None) -> bool:
        """
        End a root session's snooze, so a new trip on it acts again.

        :returns: Whether a snooze was active.
        """
        with self._lock:
            had = self._snoozed.pop(root_conversation_id, 0.0) > self._clock()
        await self._store_snooze(owner, root_conversation_id, None)
        return had

    def snoozes_for(self, user_id: str | None) -> dict[str, float]:
        """The user's active snoozes: root session id to the epoch second each one ends."""
        prefs = self.preferences(user_id)
        now = self._clock()
        with self._lock:
            held = {root: until for root, until in self._snoozed.items() if until > now}
        return {root: until for root, until in held.items() if root in prefs.snoozes}

    def _scan_persisted_fences(self, user_id: str | None) -> None:
        """Load the user's fences that survived a restart; once per user and process."""
        key = user_id or ""
        with self._lock:
            if key in self._scanned:
                return
            self._scanned.add(key)
        try:
            sessions = self._store.list_conversations(
                limit=200,
                owned_by=user_id,
                updated_after=int(self._clock() - self.setting.fence_ttl_seconds),
            )
            for conv in sessions.data:
                if FENCE_LABEL_KEY in (conv.labels or {}):
                    self.fence_for(conv)
        except Exception:
            logger.warning("could not look for persisted circuit-breaker fences", exc_info=True)
            with self._lock:
                self._scanned.discard(key)

    def fences_for(self, user_id: str | None) -> list[Fence]:
        """The active fences on the user's sessions, newest first."""
        self._scan_persisted_fences(user_id)
        with self._lock:
            roots = [root for root in list(self._fences) if self._fence_in_memory(root)]
        out: list[Fence] = []
        for root in roots:
            info = self._info_for_id(root)
            fence = self.fence_in_memory(root)
            if info is not None and fence is not None and info.user_id == user_id:
                out.append(fence)
        return sorted(out, key=lambda fence: fence.tripped_at, reverse=True)


def retry_window(setting: BurnRateSetting) -> float:
    """The retry-loop heuristic's window in seconds."""
    return setting.retry.window_seconds


def _climbed(before: SessionBurnSnapshot, after: SessionBurnSnapshot) -> bool:
    """Whether the cumulative burn rose between two snapshots."""
    return (
        after.cumulative_usd > before.cumulative_usd + 1e-9
        or after.cumulative_weighted_tokens > before.cumulative_weighted_tokens + 0.5
        or after.cumulative_raw_tokens > before.cumulative_raw_tokens + 0.5
    )


def _roots_to_cut(trip: _Trip, roots: list[RootBurn], warn_ratio: float) -> list[RootBurn]:
    """
    The highest-burning active roots whose removal brings the fleet under the warn level.

    ``roots`` holds only roots that burned in the window, so idle sessions are never
    selected; it is re-sorted here by the tripped signal, descending. The quota signal
    has no per-root share, so it cuts the top token burner only.
    """
    if not roots:
        return []
    keys = {
        "usd": lambda r: (r.usd, r.weighted_tokens, r.raw_tokens),
        "weighted_tokens": lambda r: (r.weighted_tokens, r.raw_tokens, r.usd),
        "raw_tokens": lambda r: (r.raw_tokens, r.weighted_tokens, r.usd),
    }
    roots = sorted(roots, key=keys.get(trip.signal, keys["weighted_tokens"]), reverse=True)
    if trip.signal not in ("usd", "weighted_tokens", "raw_tokens"):
        return roots[:1]
    attribute = {"usd": "usd", "weighted_tokens": "weighted_tokens", "raw_tokens": "raw_tokens"}[
        trip.signal
    ]
    remaining = sum(getattr(r, attribute) for r in roots)
    target = trip.threshold * warn_ratio
    chosen: list[RootBurn] = []
    for burn in roots:
        if chosen and remaining <= target:
            break
        chosen.append(burn)
        remaining -= getattr(burn, attribute)
    return chosen


def _describe(trip: _Trip) -> str:
    return _describe_signal(
        trip.scope, trip.signal, trip.value, trip.threshold, trip.window_seconds
    )


DEFAULT_WARN_GUIDANCE = (
    "Focus on token efficiency from here: keep file reads targeted (read the lines you need, "
    "not whole files), avoid redundant or repeated tool calls, keep command output concise, "
    "and batch related commands together."
)


def _warn_message(trip: _Trip, guidance: str | None = None) -> str:
    """
    Actionable warning injected into an active turn before the breaker fences it.

    The ``[Burn-rate circuit breaker warning]`` header, the metric summary and the fence notice
    are always present; only the closing guidance sentence is configurable.

    :param trip: The signal over its warn level.
    :param guidance: A custom prompt that replaces :data:`DEFAULT_WARN_GUIDANCE`; ``None`` or
        blank keeps the built-in token-efficiency guidance.
    """
    return (
        f"[Burn-rate circuit breaker warning] {_describe(trip)}. "
        "If burn reaches the limit, this session will be interrupted and fenced. "
        f"{(guidance or '').strip() or DEFAULT_WARN_GUIDANCE}"
    )


def _describe_signal(
    scope: str, signal: str, value: float, threshold: float, window_seconds: float
) -> str:
    unit = {
        "usd": "USD",
        "weighted_tokens": "weighted tokens",
        "raw_tokens": "raw tokens",
        "quota_velocity": "% of subscription quota",
        "retry_loop": "repeated or failing tool calls",
    }.get(signal, signal)
    who = "this session tree" if scope == "session" else "your sessions together"
    window = f"{int(window_seconds // 60)}m" if window_seconds >= 60 else f"{int(window_seconds)}s"
    return f"{who} burned {value:g} {unit} in {window} (limit {threshold:g})"


def _default_publish(session_id: str, payload: dict[str, Any]) -> None:
    from omnigent.server.routes._sessions.common import session_stream

    session_stream.publish(session_id, payload)


def _default_harness(conv: Conversation) -> str | None:
    from omnigent.server.routes._sessions.helpers import _resolve_harness

    return _resolve_harness(conv)


class ServerBreakerActions:
    """Interrupt and hard-stop through the server's own session-control helpers."""

    def __init__(
        self,
        *,
        conversation_store: ConversationStore,
        runner_router: Any,
        host_registry: Any,
        agent_store: Any = None,
    ) -> None:
        self._store = conversation_store
        self._runner_router = runner_router
        self._host_registry = host_registry
        self._agent_store = agent_store

    async def warn(self, session_id: str, message: str) -> bool:
        """Inject an in-band warning into an active turn without waking an idle session."""
        from omnigent.server.routes.sessions import _get_runner_client, _session_status_cache

        cached_status = _session_status_cache.get(session_id)
        if cached_status is not None and cached_status != "running":
            logger.debug(
                "breaker warn skipped for %s: session status is %s",
                session_id,
                cached_status,
                extra={"session_id": session_id},
            )
            return False
        client = await _get_runner_client(session_id, self._runner_router, for_control=True)
        if client is None:
            logger.debug(
                "breaker warn skipped for %s: no connected runner",
                session_id,
                extra={"session_id": session_id},
            )
            return False
        try:
            response = await client.post(
                f"/v1/sessions/{session_id}/events",
                json={
                    "type": "steer_active_turn",
                    "content": [{"type": "input_text", "text": message}],
                },
                timeout=5.0,
            )
        except Exception:
            logger.debug(
                "breaker warn failed for %s",
                session_id,
                exc_info=True,
                extra={"session_id": session_id},
            )
            return False
        if 200 <= response.status_code < 300:
            return True
        logger.debug(
            "breaker warn not delivered for %s: runner returned %d",
            session_id,
            response.status_code,
            extra={"session_id": session_id},
        )
        return False

    async def interrupt(self, session_id: str) -> bool:
        """Cancel the session's active turn the way the interrupt event does."""
        from omnigent.runtime import pending_inputs
        from omnigent.server import idle_queue
        from omnigent.server.routes.sessions import (
            _get_runner_client,
            _interrupt_fenced_sessions,
            _publish_interrupted,
        )

        _publish_interrupted(session_id)
        _interrupt_fenced_sessions.add(session_id)
        queued = pending_inputs.pending_ids(session_id)
        delivered = False
        client = await _get_runner_client(session_id, self._runner_router, for_control=True)
        if client is not None:
            try:
                response = await client.post(
                    f"/v1/sessions/{session_id}/events", json={"type": "interrupt"}, timeout=5.0
                )
                delivered = response.status_code < 400
            except Exception:
                logger.warning("breaker interrupt failed for %s", session_id, exc_info=True)
        if delivered:
            pending_inputs.mark_interrupted(session_id, queued)
            await idle_queue.drop_handed_over(session_id, queued)
        else:
            _interrupt_fenced_sessions.discard(session_id)
        return delivered

    async def hard_stop(self, session_id: str) -> bool:
        """Stop the session's runner and, for a host-launched session, the host's runner."""
        from omnigent.server import shared_runners
        from omnigent.server.routes._sessions.helpers import _owns_host_runner
        from omnigent.server.routes.sessions import (
            _get_runner_client,
            _interrupt_fenced_sessions,
            _stop_host_runner_intentionally,
            _stop_session_via_runner,
        )
        from omnigent.server.session_ended import notify_session_ended

        _interrupt_fenced_sessions.add(session_id)
        try:
            delivered = await _stop_session_via_runner(session_id, self._runner_router)
        except Exception:
            _interrupt_fenced_sessions.discard(session_id)
            raise
        if not delivered:
            _interrupt_fenced_sessions.discard(session_id)
        conv = await asyncio.to_thread(self._store.get_conversation, session_id)
        if conv is None:
            return delivered
        if conv.host_id and conv.runner_id and await _owns_host_runner(conv, self._store):
            await _stop_host_runner_intentionally(
                session_id,
                conv.host_id,
                conv.runner_id,
                self._host_registry,
                self._store,
                reason="circuit_breaker",
            )
        await notify_session_ended(
            conv, runner_router=self._runner_router, agent_store=self._agent_store
        )
        if await shared_runners.kept_by_others(conv, self._store):
            client = await _get_runner_client(session_id, self._runner_router, for_control=True)
            await shared_runners.release_session(client, session_id)
            await shared_runners.release_descendants(conv, self._store, self._runner_router)
        return delivered


_breaker: CircuitBreaker | None = None


def install_circuit_breaker(
    config: Mapping[str, Any],
    features: FeatureFlags,
    *,
    conversation_store: ConversationStore,
    runner_router: Any,
    host_registry: Any,
    agent_store: Any = None,
    user_settings: UserSettingsStore | None = None,
    inbox_store: InboxItemStore | None = None,
    multi_user: bool = False,
    setting: BurnRateSetting | None = None,
) -> CircuitBreaker | None:
    """
    Build the process's breaker from the server config and install it, or turn it off.

    The breaker runs only when the §§burn_rate_circuit_breaker§§ release feature is on and
    the config's §§mode§§ is §§audit§§ or §§enforce§§; otherwise a server behaves exactly as
    before. It uses only the conversation store's interface, so a production store and a
    SQLite test store behave the same.

    :param config: The loaded server config.
    :param features: The resolved release features.
    :param conversation_store: Store holding the persisted fences.
    :param runner_router: The server's runner router, for interrupts and stops.
    :param host_registry: The server's host registry, for host-launched runners.
    :param agent_store: Store the stopped session's harness is resolved from.
    :param user_settings: Store of the users' own thresholds, mode and snoozes; without it
        only the server's setting applies and snoozes are not kept across a restart.
    :param inbox_store: The Inbox item store the owner's alert cards go to; without it the
        breaker posts none.
    :param multi_user: Whether the server authenticates several users; with it the
        users may only tighten the server's limits unless §§enforce_ceiling§§ says otherwise.
    :param setting: The effective setting, when an admin's saved override is layered on the config;
        §§None§§ parses the config alone.
    :returns: The installed breaker, or §§None§§ when it is off.
    """
    setting = burn_rate_setting(config) if setting is None else setting
    if setting.active and not features.enabled(Feature.BURN_RATE_CIRCUIT_BREAKER):
        logger.warning(
            "%s.mode is %s but the %s feature is off; the breaker stays off",
            BURN_RATE_KEY,
            setting.mode.value,
            Feature.BURN_RATE_CIRCUIT_BREAKER.value,
        )
    if not setting.active or not features.enabled(Feature.BURN_RATE_CIRCUIT_BREAKER):
        set_circuit_breaker(None)
        set_session_fence_check(None)
        return None
    inbox_store = inbox_store or default_inbox_store(conversation_store)
    breaker = CircuitBreaker(
        setting,
        conversation_store=conversation_store,
        actions=ServerBreakerActions(
            conversation_store=conversation_store,
            runner_router=runner_router,
            host_registry=host_registry,
            agent_store=agent_store,
        ),
        user_settings=user_settings,
        notifier=(
            BreakerInboxNotifier(inbox_store, conversation_store, single_user=not multi_user)
            if inbox_store is not None
            else None
        ),
        ceiling=ceiling_enforced(setting, multi_user=multi_user),
    )
    set_circuit_breaker(breaker)

    def fence_reason(root_conversation_id: str) -> str | None:
        fence = breaker.fence_for_root(root_conversation_id)
        return breaker.deny_reason(fence) if fence is not None else None

    set_session_fence_check(fence_reason)
    logger.info("burn-rate circuit breaker is on in %s mode", setting.mode.value)
    return breaker


def default_inbox_store(conversation_store: ConversationStore) -> InboxItemStore | None:
    """
    The Inbox store beside the session metadata, for a server started without one.

    It opens the database at the conversation store's ``storage_location``, the same URI a
    production (PostgreSQL) or a test (SQLite) store reports, never a default of its own.
    """
    location = getattr(conversation_store, "storage_location", None)
    if not isinstance(location, str) or "://" not in location:
        return None
    from omnigent.stores.inbox_item_store.sqlalchemy_store import SqlAlchemyInboxItemStore

    try:
        return SqlAlchemyInboxItemStore(location)
    except Exception:
        logger.warning("The server's Inbox storage is unavailable", exc_info=True)
        return None


def set_circuit_breaker(breaker: CircuitBreaker | None) -> None:
    """Install the process's breaker, or ``None`` to turn it off."""
    global _breaker
    _breaker = breaker


def get_circuit_breaker() -> CircuitBreaker | None:
    """The process's breaker, or ``None`` when the feature is off."""
    return _breaker


__all__ = [
    "FENCE_LABEL_KEY",
    "BreakerActions",
    "CircuitBreaker",
    "Fence",
    "ServerBreakerActions",
    "get_circuit_breaker",
    "install_circuit_breaker",
    "set_circuit_breaker",
    "tool_output_is_cancelled",
    "tool_output_is_error",
]
