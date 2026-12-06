"""Deterministic detection and signaling for wedged sessions with unconsumed inputs."""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import time

from omnigent.db.db_models import current_workspace_id, normalize_uuid, workspace_scope
from omnigent.db.workspace_cache import WorkspaceScopedCache
from omnigent.runtime import pending_inputs, session_stream
from omnigent.server.schemas import SessionTurnWedgedEvent, TurnWedgedInfo
from omnigent.stores.conversation_store import ConversationStore

_logger = logging.getLogger(__name__)

DEFAULT_TURN_WEDGED_THRESHOLD_S = 900.0
DEFAULT_TURN_WEDGED_SWEEP_INTERVAL_S = 30.0
_MIN_SWEEP_INTERVAL_S = 0.1
_ACTIVE_DURABLE_PENDING_STATUSES = frozenset({"in_progress", "incomplete"})

_last_activity_at: WorkspaceScopedCache[str, float] = WorkspaceScopedCache()
_pending_since: WorkspaceScopedCache[str, float] = WorkspaceScopedCache()
_wedged_state: WorkspaceScopedCache[str, TurnWedgedInfo] = WorkspaceScopedCache()
_lock = threading.Lock()


def _canonical_id(session_id: str) -> str:
    return normalize_uuid(session_id) or session_id


def turn_wedged_threshold_s() -> float:
    """Inactivity seconds before queued unconsumed inputs mark a session wedged."""
    raw = os.environ.get("OMNIGENT_TURN_WEDGED_THRESHOLD_S")
    if raw is None or not raw.strip():
        return DEFAULT_TURN_WEDGED_THRESHOLD_S
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_TURN_WEDGED_THRESHOLD_S
    return max(0.0, value)


def turn_wedged_sweep_interval_s() -> float:
    """Seconds between background watchdog sweeps for wedged sessions."""
    raw = os.environ.get("OMNIGENT_TURN_WEDGED_SWEEP_INTERVAL_S")
    if raw is None or not raw.strip():
        return DEFAULT_TURN_WEDGED_SWEEP_INTERVAL_S
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_TURN_WEDGED_SWEEP_INTERVAL_S
    return max(_MIN_SWEEP_INTERVAL_S, value)


def reset() -> None:
    """Clear in-memory activity, pending-age, and wedged state for the active workspace."""
    with _lock:
        _last_activity_at.clear()
        _pending_since.clear()
        _wedged_state.clear()


def configure() -> None:
    """Reset process-local wedged tracking state on server lifecycle boundaries."""
    reset()


def record_activity(session_id: str, *, now: float | None = None) -> None:
    """Record item/tool/output progress and clear any active wedged episode for *session_id*."""
    cid = _canonical_id(session_id)
    ts = time.time() if now is None else float(now)
    with _lock:
        previous = _last_activity_at.get(cid, 0.0)
        _last_activity_at[cid] = max(ts, previous)
        _wedged_state.pop(cid, None)


def record_pending_input(session_id: str, *, now: float | None = None) -> None:
    """Record when queued inputs first became non-empty; preserves the earliest timestamp."""
    cid = _canonical_id(session_id)
    ts = time.time() if now is None else float(now)
    with _lock:
        _pending_since.setdefault(cid, ts)


def clear_pending_if_empty(session_id: str) -> None:
    """Drop pending-age and wedged tracking once no active pending inputs remain."""
    cid = _canonical_id(session_id)
    if pending_inputs.has_pending(cid):
        return
    with _lock:
        _pending_since.pop(cid, None)
        _wedged_state.pop(cid, None)


def evaluate_session(
    session_id: str,
    *,
    pending_inputs_count: int,
    last_activity_at: float,
    status: str | None,
    now: float | None = None,
    threshold_s: float | None = None,
    oldest_pending_at: float | None = None,
    publish: bool = True,
) -> TurnWedgedInfo | None:
    """
    Evaluate whether *session_id* is wedged and emit ``session.turn_wedged`` once per episode.

    :param session_id: Session/conversation identifier.
    :param pending_inputs_count: Count of unconsumed queued inputs on the session.
    :param last_activity_at: Persisted wall-clock timestamp (epoch seconds) of last activity.
    :param status: Current live status (``"idle"``, ``"running"``, ``"waiting"``, ``"failed"``).
    :param now: Optional wall-clock override (epoch seconds) for deterministic evaluation.
    :param threshold_s: Optional threshold override in seconds.
    :param oldest_pending_at: Optional earliest enqueue time (epoch seconds) for queued inputs.
    :param publish: Emit ``session.turn_wedged`` onto ``session_stream`` on episode entry.
    :returns: :class:`TurnWedgedInfo` while wedged, else ``None``.
    """
    cid = _canonical_id(session_id)
    if pending_inputs_count <= 0:
        with _lock:
            _pending_since.pop(cid, None)
            _wedged_state.pop(cid, None)
        return None

    ts = time.time() if now is None else float(now)
    threshold = turn_wedged_threshold_s() if threshold_s is None else max(0.0, float(threshold_s))
    newly_wedged_event: SessionTurnWedgedEvent | None = None

    with _lock:
        effective_last_activity = max(float(last_activity_at), _last_activity_at.get(cid, 0.0))
        default_pending_since = float(oldest_pending_at) if oldest_pending_at is not None else ts
        pending_since = _pending_since.setdefault(cid, default_pending_since)
        inactivity_s = max(0.0, ts - effective_last_activity)
        pending_age_s = max(0.0, ts - pending_since)

        is_wedged = inactivity_s >= threshold and (
            status in ("running", "waiting") or pending_age_s >= threshold
        )
        if not is_wedged:
            _wedged_state.pop(cid, None)
            return None

        existing = _wedged_state.get(cid)
        if existing is not None:
            info = TurnWedgedInfo(
                detected_at=existing.detected_at,
                inactivity_seconds=inactivity_s,
                threshold_seconds=threshold,
                pending_inputs_count=pending_inputs_count,
                last_activity_at=effective_last_activity,
                pending_since=pending_since,
            )
            _wedged_state[cid] = info
            return info

        info = TurnWedgedInfo(
            detected_at=ts,
            inactivity_seconds=inactivity_s,
            threshold_seconds=threshold,
            pending_inputs_count=pending_inputs_count,
            last_activity_at=effective_last_activity,
            pending_since=pending_since,
        )
        _wedged_state[cid] = info
        if publish:
            newly_wedged_event = SessionTurnWedgedEvent(
                session_id=cid,
                pending_inputs_count=pending_inputs_count,
                inactivity_seconds=inactivity_s,
                threshold_seconds=threshold,
                last_activity_at=effective_last_activity,
                detected_at=ts,
                pending_since=pending_since,
            )

    if newly_wedged_event is not None:
        session_stream.publish(cid, newly_wedged_event.model_dump())
        _logger.warning(
            "Session %s turn wedged: %d pending input(s) unconsumed after %.1fs of inactivity "
            "(threshold=%.1fs)",
            cid,
            pending_inputs_count,
            inactivity_s,
            threshold,
            extra={
                "session_id": cid,
                "pending_inputs_count": pending_inputs_count,
                "inactivity_seconds": inactivity_s,
                "threshold_seconds": threshold,
            },
        )
    return info


def _count_pending_and_oldest(
    session_id: str,
    conversation_store: ConversationStore,
) -> tuple[int, float | None]:
    """Count active in-memory and durable pending inputs, deduped by pending id."""
    in_memory = pending_inputs.snapshot_for(session_id)
    known_ids = {item["pending_id"] for item in in_memory}
    oldest = pending_inputs.oldest_enqueued_at_s(session_id)

    durable_extra = 0
    for item in conversation_store.list_pending_inputs(session_id):
        if item.status not in _ACTIVE_DURABLE_PENDING_STATUSES:
            continue
        pid = pending_inputs.make_pending_id(session_id, item.id)
        if pid not in known_ids:
            known_ids.add(pid)
            durable_extra += 1
        item_ts = getattr(item, "created_at", None)
        if isinstance(item_ts, (int, float)):
            oldest = float(item_ts) if oldest is None else min(oldest, float(item_ts))

    return len(in_memory) + durable_extra, oldest


def _sweep_active_workspace(
    conversation_store: ConversationStore,
    *,
    now: float | None = None,
    threshold_s: float | None = None,
) -> list[str]:
    """Evaluate queued sessions in the active workspace and return newly wedged ids."""
    from omnigent.server.routes._sessions.helpers import _session_status_from_cache

    with _lock:
        tracked = set(_pending_since.keys())
    candidates = sorted(set(pending_inputs.active_conversation_ids()) | tracked)
    newly_wedged: list[str] = []

    for cid in candidates:
        conv = conversation_store.get_conversation(cid)
        if conv is None or conv.archived:
            with _lock:
                _pending_since.pop(cid, None)
                _wedged_state.pop(cid, None)
            continue

        pending_count, oldest_pending_at = _count_pending_and_oldest(cid, conversation_store)
        with _lock:
            was_wedged = cid in _wedged_state
        status = _session_status_from_cache(cid, conv.live_status)
        result = evaluate_session(
            cid,
            pending_inputs_count=pending_count,
            last_activity_at=float(conv.updated_at),
            status=status,
            now=now,
            threshold_s=threshold_s,
            oldest_pending_at=oldest_pending_at,
            publish=True,
        )
        if result is not None and not was_wedged:
            newly_wedged.append(cid)

    return newly_wedged


def sweep_once(
    conversation_store: ConversationStore,
    *,
    now: float | None = None,
    threshold_s: float | None = None,
) -> list[str]:
    """Evaluate queued sessions across every active workspace and return newly wedged ids."""
    with _lock:
        tracked_workspaces = set(_pending_since.workspace_ids())
    workspace_ids = sorted(
        {current_workspace_id(), *pending_inputs.active_workspace_ids(), *tracked_workspaces}
    )
    newly_wedged: list[str] = []
    for ws_id in workspace_ids:
        with workspace_scope(ws_id):
            newly_wedged.extend(
                _sweep_active_workspace(
                    conversation_store,
                    now=now,
                    threshold_s=threshold_s,
                )
            )
    return newly_wedged


async def run_watchdog_loop(
    conversation_store: ConversationStore,
    *,
    interval_s: float | None = None,
) -> None:
    """Periodically sweep queued sessions for wedged turns until cancelled."""
    while True:
        sleep_s = (
            turn_wedged_sweep_interval_s()
            if interval_s is None
            else max(_MIN_SWEEP_INTERVAL_S, float(interval_s))
        )
        await asyncio.sleep(sleep_s)
        try:
            await asyncio.to_thread(sweep_once, conversation_store)
        except asyncio.CancelledError:
            raise
        except Exception:
            _logger.warning("Turn-wedged watchdog sweep failed", exc_info=True)
