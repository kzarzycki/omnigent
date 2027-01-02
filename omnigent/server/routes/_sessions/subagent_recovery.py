"""Sub-agent loss notification, parent revival, and interrupted-session recovery helpers."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

import httpx

from omnigent.entities import Conversation
from omnigent.runner.subagent_work import (
    _SUBAGENT_DELIVERY_MISSING_PARENT_INBOX,
    _SUBAGENT_LOST_STATUS,
    SUBAGENT_DISPATCH_ID_LABEL_KEY,
)
from omnigent.server import session_subscriptions
from omnigent.server.routes._sessions.helpers import (
    _is_codex_native_subagent,
    _is_devin_native_subagent,
)
from omnigent.server.schemas import ErrorDetail

if TYPE_CHECKING:
    from omnigent.runtime import RunnerRouter
    from omnigent.server.routes._sessions.orchestration import _RunnerForwardResult
    from omnigent.stores.conversation_store import ConversationStore

_logger = logging.getLogger("omnigent.server.routes._sessions.orchestration")

# (parent, child) pairs already logged as waiting for a parent that can't be relaunched.
# custom-lint: disable-next=workspace-scoped-cache -- keys are globally unique session ids
_unwoken_parent_logged: set[tuple[str, str]] = set()

# Persisted failure codes for a child whose runner went away mid-turn.
_RUNNER_LOSS_ERROR_CODES = frozenset({"runner_disconnected", "runner_failed_to_start"})


async def _forward_subagent_status_to_parent_runner(
    child_conv: Conversation,
    runner_router: RunnerRouter | None,
    conversation_store: ConversationStore,
    forward_body: dict[str, Any],
    runner_result: _RunnerForwardResult | None,
) -> _RunnerForwardResult | None:
    """
    Deliver a sub-agent terminal status through the runner holding the parent inbox.

    A host-bound child is not always on its parent's runner: when the shared
    runner stops, the child can be relaunched alone (a message or resource
    access while the parent is down goes through ``_launch_runner_on_host``,
    which does not heal via the parent). Its terminal status then reaches its
    own live runner, which has no inbox for the parent: it answers 503
    ``missing_parent_inbox`` on every retry, or, for a parent that is itself a
    sub-agent, acknowledges with that reason and keeps the result. When the
    child's runner is gone instead (a disconnect, a refused launch), nothing
    reached a runner at all. In each case the parent's runner builds the
    child's work entry from the server snapshot, queues the result in the
    parent's inbox and wakes it. The child stays bound to its own runner.

    :param child_conv: The sub-agent child whose terminal status was not delivered.
    :param runner_router: Router used to resolve the parent's runner client,
        or ``None`` in in-process setups.
    :param conversation_store: Store used to look up the parent.
    :param forward_body: The ``external_session_status`` event body to POST.
    :param runner_result: The child runner's answer to the first forward, or
        ``None`` when the child's runner could not be reached.
    :returns: The parent runner's result, or ``None`` when the child's runner
        answered for any other reason, the parent shares the child's runner, or
        the parent has no reachable runner (the caller keeps its own outcome; a
        ``subagent_delivery_not_confirmed`` 503 gets a bounded forwarder retry).
    """
    from omnigent.server.routes._sessions import orchestration as _orch

    if runner_result is not None:
        try:
            reason = json.loads(runner_result.body).get("reason")
        except (ValueError, AttributeError):
            return None
        if reason != _SUBAGENT_DELIVERY_MISSING_PARENT_INBOX:
            return None
    parent_id = child_conv.parent_conversation_id
    if not parent_id or parent_id == child_conv.id:
        return None
    parent = await asyncio.to_thread(conversation_store.get_conversation, parent_id)
    if parent is None or parent.runner_id is None or parent.runner_id == child_conv.runner_id:
        return None
    client = await _orch._get_runner_client(parent_id, runner_router, conversation=parent)
    if client is None:
        return None
    try:
        resp = await client.post(
            f"/v1/sessions/{child_conv.id}/events",
            json=forward_body,
            timeout=5.0,
        )
    except (httpx.HTTPError, ConnectionError):
        return None
    _logger.info(
        "Delivered sub-agent %s terminal status through parent %s runner %s: %d",
        child_conv.id,
        parent_id,
        parent.runner_id,
        resp.status_code,
        extra={"session_id": child_conv.id},
    )
    if runner_result is not None and runner_result.status_code < 300 and resp.status_code >= 300:
        # The child's runner acknowledged and keeps the result; don't turn
        # that into a retry loop.
        return None
    return _orch._RunnerForwardResult(status_code=resp.status_code, body=resp.text)


async def _revive_subagent_parent(
    child_conv: Conversation,
    runner_router: RunnerRouter | None,
    conversation_store: ConversationStore,
) -> bool:
    """
    Relaunch a sub-agent's parent whose runner is gone, so the child's result reaches it.

    Nothing is delivered here: the relaunched runner's connect re-sends a loss
    notice and its init re-queues an undelivered dispatch, and a forwarder's
    retry lands on it. A parent that can't be relaunched (not host-bound, host
    offline, out of attempts) is logged once per child.

    :param child_conv: The sub-agent whose result or notice found no parent runner.
    :param runner_router: Router used to check the parent's runner.
    :param conversation_store: Store used to read the parent.
    :returns: ``False`` when no parent will ever take the result (deleted or
        archived); ``True`` otherwise.
    """
    from omnigent.server import session_revival
    from omnigent.server.routes._sessions import orchestration as _orch

    parent_id = child_conv.parent_conversation_id
    if not parent_id or parent_id == child_conv.id:
        return False
    parent = await asyncio.to_thread(conversation_store.get_conversation, parent_id)
    if parent is None or parent.archived:
        return False
    # A client resolves for a runner whose tunnel already dropped; ask the registry.
    if (
        parent.runner_id is not None
        and runner_router is not None
        and runner_router.runner_is_online(parent.runner_id)
    ):
        return True
    if (
        parent.parent_conversation_id is None
        and _orch._session_status_cache.get(parent.id, parent.live_status)
        in _orch._MID_TURN_STATUSES
    ):
        # Its own loss may be processed after this relaunch initializes it.
        session_revival.note_interrupted(parent.id, parent.runner_id)
    if session_revival.revive(parent, why=f"sub-agent {child_conv.id} has a result for it"):
        return True
    if (parent_id, child_conv.id) not in _unwoken_parent_logged:
        _unwoken_parent_logged.add((parent_id, child_conv.id))
        _logger.warning(
            "Parent %s of sub-agent %s has no runner and can't be relaunched; "
            "the result waits until the parent runs again",
            parent_id,
            child_conv.id,
            extra={"session_id": child_conv.id},
        )
    return True


async def _revive_interrupted_session(
    session_id: str,
    conversation_store: ConversationStore,
    *,
    runner_id: str | None,
) -> None:
    """
    Relaunch a top-level session whose runner died mid-turn, so it continues.

    The caller recorded the interruption (:func:`session_revival.note_interrupted`)
    before publishing the failure; the relaunched runner's init reads it.

    A sub-agent is left to its parent, which gets the loss notice. Best-effort:
    never raises.

    :param session_id: The session the departed runner interrupted.
    :param conversation_store: Store used to read the session.
    :param runner_id: The departed runner; the row may already name its successor.
    :returns: None.
    """
    from omnigent.server import session_revival
    from omnigent.server.routes._sessions import orchestration as _orch

    try:
        conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        dead = runner_id or (conv.runner_id if conv is not None else None)
        # A row already on another runner was relaunched and initialized since;
        # a turn a person cancelled has nothing to continue.
        if (
            conv is None
            or conv.parent_conversation_id is not None
            or conv.runner_id != dead
            or conv.id in _orch._interrupt_fenced_sessions
        ):
            return
        if runner_id is None:
            # A relay that didn't know its runner couldn't record it up front.
            session_revival.note_interrupted(conv.id, dead)
        session_revival.revive(conv, why="its runner died mid-turn")
    except Exception:
        _logger.warning(
            "Could not relaunch interrupted session %s",
            session_id,
            exc_info=True,
            extra={"session_id": session_id},
        )


async def _notify_parent_of_lost_subagent(
    session_id: str,
    error: ErrorDetail,
    conversation_store: ConversationStore,
    *,
    snapshot: Conversation | None = None,
    turn_id: str | None = None,
    notify_subscribers: bool = True,
) -> None:
    """
    Tell a sub-agent's parent that the child stopped mid-turn with its runner.

    Also tells the session's subscribers: ``cancelled`` for an intentional
    stop, ``failed`` for a lost runner.

    The child never reports a turn-end, so without this the parent waits on
    it with no result. A child with no stamped dispatch id is reported as a
    failed turn. Otherwise the notice is sent as status ``lost`` with that id,
    which the parent's runner delivers as a ``failed`` result only while that
    same dispatch is still in flight, keeping the dispatch open: if the child
    is relaunched
    (``restore_active_children``) and finishes, its real result replaces this
    one and is delivered again. A runner that predates ``lost`` ignores it, so
    it never closes a dispatch for good. A parent with no reachable runner,
    including one on the same departed runner, is relaunched unless the stop
    was deliberate; its restart recovers the child. Best-effort: never raises.

    :param session_id: The session the departed runner interrupted.
    :param error: The cause the sweep or relay recorded, e.g.
        ``ErrorDetail(code="runner_disconnected", message="...")`` or
        :data:`_RUNNER_STOPPED_MID_TURN`.
    :param conversation_store: Store used to look up the session and parent.
    :param snapshot: The session row when the caller already holds it.
    :param turn_id: The interrupted turn's response id, when known.
    :param notify_subscribers: ``False`` for a re-send of a notice already
        given to subscribers.
    :returns: None.
    """
    from omnigent.runtime import get_runner_router
    from omnigent.server.routes._sessions import orchestration as _orch

    if notify_subscribers:
        session_subscriptions.notify_turn_end(
            session_id,
            "cancelled" if error is _orch._RUNNER_STOPPED_MID_TURN else "failed",
            turn_id,
        )
    try:
        conv = snapshot or await asyncio.to_thread(conversation_store.get_conversation, session_id)
        if (
            conv is None
            or conv.kind != "sub_agent"
            or _is_codex_native_subagent(conv)
            or _is_devin_native_subagent(conv)
        ):
            return
        data: dict[str, Any]
        if dispatch_id := conv.labels.get(SUBAGENT_DISPATCH_ID_LABEL_KEY):
            data = {"status": _SUBAGENT_LOST_STATUS, "work_id": dispatch_id}
        else:
            # A child briefed by plain messages has no dispatch to keep open, and the
            # runner ignores a ``lost`` notice naming none: report the failed turn.
            data = {"status": "failed", "turn_outcome": "failed"}
        forward_body: dict[str, Any] = {
            "type": _orch._EXTERNAL_SESSION_STATUS_TYPE,
            "data": {
                **data,
                "output": (
                    f"Error: sub-agent session {conv.id} stopped mid-turn: {error.message} "
                    "It may be relaunched and resume; a later result from it replaces this "
                    "one. Inspect its session before retrying."
                ),
            },
        }
        router = get_runner_router()
        # Before the forward, which can outlast this relay: a parent with no runner is
        # relaunched, and its connect re-sends this notice. A deliberate stop is left down.
        if error is not _orch._RUNNER_STOPPED_MID_TURN:
            await _orch._revive_subagent_parent(conv, router, conversation_store)
        await _orch._forward_subagent_status_to_parent_runner(
            conv, router, conversation_store, forward_body, None
        )
    except Exception:
        _logger.warning(
            "Could not tell the parent of sub-agent %s that it stopped",
            session_id,
            exc_info=True,
            extra={"session_id": session_id},
        )


async def _resend_lost_subagent_notice(
    conv: Conversation, conversation_store: ConversationStore
) -> None:
    """
    Send again the loss notice of a sub-agent its runner's departure failed.

    The first notice is dropped while the parent's runner is unreachable. The
    persisted failure lets a later sweep, or the parent runner's reconnect, try
    again; the parent's runner ignores it once that dispatch has settled.

    :param conv: The child row, with its labels.
    :param conversation_store: Store used to look up the parent.
    :returns: None.
    """
    from omnigent.server.routes._sessions import orchestration as _orch

    if conv.kind != "sub_agent":
        return
    if _orch._session_status_cache.get(conv.id, conv.live_status) != "failed":
        return
    error = _orch._last_task_error_from_labels(conv.labels)
    if error is None or error["code"] not in _RUNNER_LOSS_ERROR_CODES:
        return
    await _orch._notify_parent_of_lost_subagent(
        conv.id,
        ErrorDetail(code=error["code"], message=error["message"]),
        conversation_store,
        snapshot=conv,
        notify_subscribers=False,
    )


async def _resend_lost_subagent_notices(
    parent_ids: Sequence[str], conversation_store: ConversationStore
) -> None:
    """
    Re-send loss notices for the children of sessions on a reconnected runner.

    A child bound to that same runner is skipped: its parent's runner is back,
    so its notice would be a no-op that still reads the parent row.

    :param parent_ids: Sessions bound to the runner that just connected.
    :param conversation_store: Store used to list and read the children.
    :returns: None. Best-effort: never raises.
    """
    from omnigent.server.routes._sessions import orchestration as _orch

    on_this_runner = set(parent_ids)
    try:
        children = await asyncio.to_thread(
            conversation_store.list_child_conversation_ids_by_parent, list(parent_ids)
        )
        child_ids = [
            child_id
            for ids in children.values()
            for child_id in ids
            if child_id not in on_this_runner
        ]
        if not child_ids:
            return
        rows = await asyncio.to_thread(conversation_store.get_conversations, child_ids)
    except Exception:
        _logger.warning("Could not re-send sub-agent loss notices", exc_info=True)
        return
    for child in rows.values():
        await _orch._resend_lost_subagent_notice(child, conversation_store)
