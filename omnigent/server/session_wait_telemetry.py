"""Server-side structured wait/idle transition telemetry for sessions.

Tracks why a session is waiting or idle (``child_session``, ``host_lock``,
``ci_queue``, ``runner_offline``, ``user_or_pm``) and what woke it back up.
Writes are best-effort and routed through :mod:`omnigent.server.session_live_state`'s
ordered single-worker executor so hot paths stay non-blocking and ordered.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence

from omnigent.db.workspace_cache import WorkspaceScopedCache
from omnigent.stores import ConversationStore

_logger = logging.getLogger(__name__)

WAIT_KINDS: tuple[str, ...] = (
    "child_session",
    "host_lock",
    "ci_queue",
    "runner_offline",
    "user_or_pm",
)

_pending_wake_triggers: WorkspaceScopedCache[str, str] = WorkspaceScopedCache()


def reset_state() -> None:
    """Clear in-memory pending wake triggers (called when live-state is reconfigured)."""
    _pending_wake_triggers.clear()


def note_wake_trigger(session_id: str, wake_trigger: str, *, overwrite: bool = True) -> None:
    """Remember a pending wake trigger for *session_id*'s next transition to ``running``."""
    if not overwrite and session_id in _pending_wake_triggers:
        return
    _pending_wake_triggers[session_id] = wake_trigger


def consume_wake_trigger(session_id: str, default: str = "turn_started") -> str:
    """Return and clear any recorded wake trigger for *session_id*, else *default*."""
    return _pending_wake_triggers.pop(session_id, default)


def _supports_wait_transitions(store: ConversationStore) -> bool:
    return callable(getattr(store, "record_wait_transition", None)) and callable(
        getattr(store, "close_wait_transition", None)
    )


def _open_wait_kind(store: ConversationStore, session_id: str) -> str | None:
    get_open = getattr(store, "get_open_wait_transition", None)
    if callable(get_open):
        open_row = get_open(session_id)
        return getattr(open_row, "wait_kind", None) if open_row is not None else None
    list_wait = getattr(store, "list_wait_transitions", None)
    if callable(list_wait):
        result = list_wait(session_id, limit=10, order="desc")
        if isinstance(result, tuple) and result and isinstance(result[0], Sequence):
            for row in result[0]:
                if getattr(row, "ended_at_ms", None) is None:
                    kind = getattr(row, "wait_kind", None)
                    return kind if isinstance(kind, str) else None
    return None


def _effective_session_status(store: ConversationStore, session_id: str) -> str | None:
    from omnigent.server import session_live_state

    status = session_live_state.last_live_status(session_id)
    if status is not None:
        return status
    get_conv = getattr(store, "get_conversation", None)
    if callable(get_conv):
        conv = get_conv(session_id)
        if conv is not None:
            live = getattr(conv, "live_status", None)
            if isinstance(live, str):
                return live
    return None


def infer_wait_reason(
    store: ConversationStore,
    session_id: str,
    *,
    status: str,
    blocked_on: str | None = None,
) -> tuple[str, str | None, str | None]:
    """Infer ``(wait_kind, target_id, detail)`` when *session_id* enters a non-running state."""
    from omnigent.server import session_live_state

    active_child_id = session_live_state.first_active_child_id(session_id)
    if active_child_id is not None or session_live_state.has_active_child(session_id):
        return ("child_session", active_child_id, blocked_on or None)

    list_subs = getattr(store, "list_session_subscriptions", None)
    if callable(list_subs):
        try:
            subscriptions = list_subs(session_id, limit=1)
        except Exception:  # noqa: BLE001 - best-effort inference
            subscriptions = []
        if isinstance(subscriptions, list) and subscriptions:
            first_target = subscriptions[0]
            return (
                "child_session",
                first_target if isinstance(first_target, str) else None,
                blocked_on or None,
            )

    detail = blocked_on or ("session_failed" if status == "failed" else None)
    return ("user_or_pm", None, detail)


def on_live_status_transition(
    store: ConversationStore,
    session_id: str,
    status: str,
    *,
    blocked_on: str | None = None,
) -> None:
    """Update wait-transition telemetry when *session_id*'s live status changes."""
    if not _supports_wait_transitions(store):
        return
    try:
        if status == "running":
            wake_trigger = consume_wake_trigger(session_id, default="turn_started")
            store.close_wait_transition(session_id, wake_trigger=wake_trigger)
            return
        if status in ("idle", "waiting", "failed"):
            # Keep runner_offline sticky until reconnect, running, or explicit wait-state.
            if _open_wait_kind(store, session_id) == "runner_offline":
                return
            wait_kind, target_id, detail = infer_wait_reason(
                store, session_id, status=status, blocked_on=blocked_on
            )
            store.record_wait_transition(
                session_id,
                wait_kind=wait_kind,
                target_id=target_id,
                detail=detail,
            )
    except Exception:
        _logger.warning(
            "wait transition update failed for session=%s status=%s",
            session_id,
            status,
            exc_info=True,
        )


def on_subscription_added(
    store: ConversationStore,
    subscriber_id: str,
    target_id: str,
    *,
    live_status: str | None,
) -> None:
    """Attribute an idle/waiting subscriber's wait to ``child_session`` upon subscribing."""
    if live_status not in ("idle", "waiting") or not _supports_wait_transitions(store):
        return
    from omnigent.server import session_live_state

    def _record() -> None:
        if _open_wait_kind(store, subscriber_id) == "runner_offline":
            return
        store.record_wait_transition(
            subscriber_id,
            wait_kind="child_session",
            target_id=target_id,
        )

    if session_live_state.conversation_store() is store:
        session_live_state.submit("wait_transition_subscription", _record)
    else:
        try:
            _record()
        except Exception:
            _logger.warning(
                "subscription wait transition update failed for session=%s",
                subscriber_id,
                exc_info=True,
            )


def record_runner_offline_for_runner(
    store: ConversationStore,
    runner_id: str,
    *,
    detail: str | None = None,
) -> None:
    """Record ``runner_offline`` wait transitions for unarchived sessions on *runner_id*."""
    if not _supports_wait_transitions(store):
        return
    list_by_runner = getattr(store, "list_conversations_by_runner_id", None)
    if not callable(list_by_runner):
        return
    try:
        convs = list_by_runner(runner_id)
    except Exception:
        _logger.warning(
            "runner_offline wait lookup failed for runner=%s",
            runner_id,
            exc_info=True,
        )
        return
    if not isinstance(convs, Sequence):
        return
    record_runner_offline_for_sessions(
        store,
        runner_id,
        [conv.id for conv in convs if not getattr(conv, "archived", False)],
        detail=detail,
    )


def record_runner_offline_for_sessions(
    store: ConversationStore,
    runner_id: str,
    session_ids: Sequence[str],
    *,
    detail: str | None = None,
) -> None:
    """Record ``runner_offline`` wait transitions for explicit *session_ids*."""
    if not session_ids or not _supports_wait_transitions(store):
        return
    for session_id in session_ids:
        try:
            store.record_wait_transition(
                session_id,
                wait_kind="runner_offline",
                target_id=runner_id,
                detail=detail,
            )
        except Exception:
            _logger.warning(
                "runner_offline wait transition failed for session=%s runner=%s",
                session_id,
                runner_id,
                exc_info=True,
            )


def record_runner_reconnected_for_sessions(
    store: ConversationStore,
    runner_id: str,
    session_ids: Sequence[str],
) -> None:
    """Close ``runner_offline`` waits on reconnect and reopen inferred wait if not running."""
    if not session_ids or not _supports_wait_transitions(store):
        return
    for session_id in session_ids:
        try:
            if _open_wait_kind(store, session_id) != "runner_offline":
                continue
            closed = store.close_wait_transition(
                session_id,
                wake_trigger="runner_reconnected",
            )
            if closed is None:
                continue
            current_status = _effective_session_status(store, session_id)
            if current_status != "running":
                effective_status = (
                    current_status if current_status in ("idle", "waiting", "failed") else "idle"
                )
                wait_kind, target_id, detail = infer_wait_reason(
                    store,
                    session_id,
                    status=effective_status,
                )
                store.record_wait_transition(
                    session_id,
                    wait_kind=wait_kind,
                    target_id=target_id,
                    detail=detail,
                )
        except Exception:
            _logger.warning(
                "runner_reconnected wait close failed for session=%s runner=%s",
                session_id,
                runner_id,
                exc_info=True,
            )


def submit_runner_offline_for_sessions(
    store: ConversationStore,
    runner_id: str,
    session_ids: Sequence[str],
    *,
    detail: str | None = None,
) -> None:
    """Queue ``runner_offline`` wait transitions on the ordered live-state worker."""
    if not session_ids or not _supports_wait_transitions(store):
        return
    from omnigent.server import session_live_state

    session_live_state.submit(
        "wait_transition_runner_offline",
        lambda: record_runner_offline_for_sessions(store, runner_id, session_ids, detail=detail),
    )


def submit_runner_reconnected_for_sessions(
    store: ConversationStore,
    runner_id: str,
    session_ids: Sequence[str],
) -> None:
    """Queue ``runner_reconnected`` wait closes on the ordered live-state worker."""
    if not session_ids or not _supports_wait_transitions(store):
        return
    from omnigent.server import session_live_state

    session_live_state.submit(
        "wait_transition_runner_reconnected",
        lambda: record_runner_reconnected_for_sessions(store, runner_id, session_ids),
    )
