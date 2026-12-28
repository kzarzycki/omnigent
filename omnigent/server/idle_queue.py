"""Hold a message for a busy session and deliver it, in order, once the session goes idle.

A message sent with ``delivery="queue_on_idle"`` to a session that is mid-turn is saved
as a durable pending input (the same conversation-store rows startup inputs use, so it
survives a server restart) and is never pasted into the running turn. Each time the
session's turn settles, the oldest held message is delivered through the ordinary
message path as the next turn, and the next one waits for that turn to settle in turn.

A peer message to a session the burn-rate circuit breaker fenced is held the same way, and
nothing held is delivered until the fence is lifted or expires.

Everything that decides, saves or delivers for one session runs under that session's lock.
A message handed over reserves the session until its turn ends, so no second message
enters that turn, and a message sent while earlier ones wait is saved behind them.

A native message handed over stays saved until its transcript echo replaces it. One whose
echo never comes is settled into the transcript as unconfirmed after a bounded wait, which a
restart starts again, so it cannot count as pending for good.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import json
import logging
import math
import time
import uuid
from collections.abc import Callable, Coroutine, Iterable
from typing import Any

import httpx
from starlette.datastructures import Headers

from omnigent.entities.conversation import (
    Conversation,
    ConversationItem,
    ErrorData,
    MessageData,
    NewConversationItem,
    StartupInputOptions,
    SubscriptionNotice,
)
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runtime import pending_inputs
from omnigent.server.schemas import SessionEventInput, SessionStartupInput
from omnigent.server.startup_inputs import (
    RECEIPT_TIMEOUT_S,
    UNCONFIRMED_INPUT_NOTE,
    StartupDispatch,
    commit_unechoed_input,
    input_content,
    is_idle_queued,
    message_drop_reason,
    message_text,
    report_dropped_message,
    startup_input_context,
    startup_input_event,
)
from omnigent.stores.conversation_store import (
    PENDING_INPUT_RESPONSE_ID,
    ConversationNotFoundError,
    ConversationStore,
)

_logger = logging.getLogger(__name__)

# Marks a session that may hold messages, so a restart can find them without a scan.
QUEUE_LABEL = "omnigent.queue_on_idle"
# The state a restart must not lose: a quiet native pane, a message handed over whose turn
# has not shown as running, and the last turn end already acted on (JSON, no schema change).
STATE_LABEL = "omnigent.queue_on_idle.state"
# Marks a session with messages that could not be sent, so its snapshot still shows them once
# nothing is waiting.
FAILED_LABEL = "omnigent.queue_on_idle.failed"
# How long a delivery that has not yet shown a running turn keeps followers behind it.
_RESERVE_TTL_S = 60.0
# How long a quiet native pane may stay idle before its turn counts as over. An interrupt or
# a slash command ends a turn without ever confirming it, so waiting for the confirmed idle
# would hold messages for good.
# ponytail: a turn that looks idle for longer gets the message into the harness's own input
# queue; narrow this if a harness can be idle that long mid-turn.
_QUIET_TTL_S = 60.0
# A message that could not be sent is retried after 1, 2, 4... seconds, at most this many times.
_MAX_RETRIES = 6
_MAX_RETRY_DELAY_S = 30.0

_app: Any = None
_store: ConversationStore | None = None
_dispatch: StartupDispatch | None = None
# custom-lint: disable-next=workspace-scoped-cache -- keys are globally unique session ids
_locks: dict[str, asyncio.Lock] = {}
# custom-lint: disable-next=workspace-scoped-cache -- task objects
_tasks: set[asyncio.Task[Any]] = set()
# Sessions that may hold messages: filled on save and on restart, so an idle edge for any
# other session costs nothing.
# custom-lint: disable-next=workspace-scoped-cache -- keys are globally unique session ids
_may_hold: set[str] = set()
# Sessions with a delivery in flight, mapped to (edge count when reserved, monotonic seconds
# when reserved or infinity once its turn has shown as running, wall-clock seconds when
# reserved). Cleared when a status edge newer than the reservation ends that turn.
# custom-lint: disable-next=workspace-scoped-cache -- keys are globally unique session ids
_reserved: dict[str, tuple[int, float, float]] = {}
# The turn end last acted on for a session, so a retried report of it is not counted twice.
# custom-lint: disable-next=workspace-scoped-cache -- keys are globally unique session ids
_consumed: dict[str, str] = {}
# The session whose message this request just let through, for undoing it if the request fails.
_admitted: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "idle_queue_admitted", default=None
)
# Counts status edges, so an edge that predates a delivery cannot end that delivery's turn.
_edges = 0
# Sessions whose last edge was an idle that did not confirm the end of a turn, mapped to the
# wall-clock seconds when the pane first went quiet.
# custom-lint: disable-next=workspace-scoped-cache -- keys are globally unique session ids
_quiet: dict[str, float] = {}
# custom-lint: disable-next=workspace-scoped-cache -- keys are globally unique session ids
_retries: dict[str, int] = {}
# Sessions with a timer set for their fence's expiry, mapped to that expiry.
# custom-lint: disable-next=workspace-scoped-cache -- keys are globally unique session ids
_fence_wakes: dict[str, float] = {}


def configure(app: Any, store: ConversationStore | None, dispatch: StartupDispatch | None) -> None:
    """Install the app, store and message dispatcher the drain delivers through."""
    global _app, _store, _dispatch
    _app, _store, _dispatch = app, store, dispatch
    if store is None:
        _may_hold.clear()
        _reserved.clear()
        _quiet.clear()
        _retries.clear()
        _consumed.clear()
        _fence_wakes.clear()


def session_lock(session_id: str) -> asyncio.Lock:
    """The lock that orders saving, delivering and admitting messages for one session."""
    return _locks.setdefault(session_id, asyncio.Lock())


def _native(conv: Conversation) -> bool:
    """
    Whether *conv*'s idle edges can mean a quiet pane rather than the end of its turn.

    Only a native terminal whose forwarder marks finished turns (``turn_completed``) has
    such edges; every other harness, native ones included, reports a finished turn as a
    bare idle, so treating that idle as a quiet pane would hold its messages for good.
    """
    from omnigent.native.native_coding_agents import confirms_turn_ends
    from omnigent.server.routes._sessions.orchestration import _native_pane_harness

    state = getattr(_app, "state", None)
    try:
        return confirms_turn_ends(
            _native_pane_harness(
                conv,
                agent_store=getattr(state, "agent_store", None),
                agent_cache=getattr(state, "agent_cache", None),
            )
        )
    except Exception:
        _logger.warning("Could not tell which harness %s runs", conv.id, exc_info=True)
        return True


async def is_busy(session_id: str, conv: Conversation) -> bool:
    """
    Whether a turn may be in flight for *session_id*.

    True while its status is running, while a held message has been handed over and its
    turn has not ended, and, in a native terminal that marks finished turns, for
    ``_QUIET_TTL_S`` after an idle edge that only reports a quiet pane (the turn can still be
    going).
    """
    from omnigent.server.routes._sessions.helpers import _session_status_cache

    reservation = _reserved.get(session_id)
    if reservation is not None:
        reserved_at = reservation[1]
        if reserved_at == math.inf:
            # A turn that showed running ends on an edge, or once its pane stays quiet.
            quiet_since = _quiet.get(session_id)
            if quiet_since is None or time.time() - quiet_since < _QUIET_TTL_S:
                return True
        elif time.monotonic() - reserved_at < _RESERVE_TTL_S:
            return True
        # Nothing started, or the turn's pane has been quiet for too long.
        _reserved.pop(session_id, None)
        await _persist(session_id)
    status = _session_status_cache.get(session_id, conv.live_status)
    if status == "running":
        return True
    if session_id in _quiet:
        if (
            status == "idle"
            and time.time() - _quiet[session_id] < _QUIET_TTL_S
            and await asyncio.to_thread(_native, conv)
        ):
            return True
        _quiet.pop(session_id, None)
    return False


def _wake_when_quiet_expires(session_id: str) -> None:
    """Look again once the quiet pane is old enough: no further status edge may come."""
    since = _quiet.get(session_id)
    if since is not None:
        remaining = max(0.0, since + _QUIET_TTL_S - time.time())
        # Past the expiry, since a timer may fire a clock tick early.
        _later(remaining + 0.1, lambda: notify_idle(session_id))


def _reserve(session_id: str) -> None:
    """Keep later messages behind a delivery that has not started its turn yet."""
    _reserved[session_id] = (_edges, time.monotonic(), time.time())
    _later(_RESERVE_TTL_S + 1, lambda: _spawn(_expire_reservation(session_id)))


async def _expire_reservation(session_id: str) -> None:
    async with session_lock(session_id):
        reservation = _reserved.get(session_id)
        if (
            reservation is not None
            and reservation[1] != math.inf
            and time.monotonic() - reservation[1] >= _RESERVE_TTL_S
        ):
            _reserved.pop(session_id, None)
            await _persist(session_id)
            await _drain_guarded(session_id)


async def _persist(session_id: str) -> None:
    """
    Save the session's in-memory queue state in its labels, so a restart keeps it.

    Called under the session's lock. Never raises: a failed write only means a restart may
    not see this state.
    """
    store = _store
    if store is None:
        return
    state: dict[str, Any] = {}
    if session_id in _quiet:
        state["quiet"] = True
        state["quiet_at"] = _quiet[session_id]
    reservation = _reserved.get(session_id)
    if reservation is not None:
        state["handoff_at"] = reservation[2]
        state["running"] = reservation[1] == math.inf
    if session_id in _consumed and (
        session_id in _may_hold or session_id in _quiet or session_id in _reserved
    ):
        state["consumed"] = _consumed[session_id]
    try:
        if state:
            await asyncio.to_thread(
                store.set_labels,
                session_id,
                {STATE_LABEL: json.dumps(state), QUEUE_LABEL: "1"},
            )
        else:
            with _suppress_missing():
                await asyncio.to_thread(store.delete_label, session_id, STATE_LABEL)
    except Exception:
        _logger.warning("Could not save the queue state of %s", session_id, exc_info=True)


def _restore(session_id: str, labels: dict[str, str], live_status: str | None) -> bool:
    """
    Load the state :func:`_persist` saved for *session_id*.

    A saved running turn is restored only while *live_status* still says it runs: otherwise
    its end was missed, and no later edge would release the reservation.

    :returns: Whether a stale running turn was dropped, so the saved state needs rewriting.
    """
    try:
        state = json.loads(labels.get(STATE_LABEL, "{}"))
    except ValueError:
        return False
    if not isinstance(state, dict):
        return False
    if state.get("quiet") is True:
        quiet_at = state.get("quiet_at")
        # Saved without a time: count from now.
        _quiet[session_id] = quiet_at if isinstance(quiet_at, (int, float)) else time.time()
        _wake_when_quiet_expires(session_id)
    consumed = state.get("consumed")
    if isinstance(consumed, str):
        _consumed[session_id] = consumed
    handoff_at = state.get("handoff_at")
    if isinstance(handoff_at, (int, float)):
        age = time.time() - handoff_at
        if state.get("running") is True:
            if live_status != "running":
                return True
            _reserved[session_id] = (_edges, math.inf, float(handoff_at))
        elif 0 <= age < _RESERVE_TTL_S:
            _reserved[session_id] = (_edges, time.monotonic() - age, float(handoff_at))
            _later(_RESERVE_TTL_S - age + 1, lambda: _spawn(_expire_reservation(session_id)))
    return False


def _later(delay: float, call: Callable[[], None]) -> None:
    try:
        asyncio.get_running_loop().call_later(delay, call)
    except RuntimeError:
        return


def note_status(
    session_id: str,
    status: str,
    *,
    turn_completed: bool,
    previous: str | None,
    response_id: str | None = None,
) -> None:
    """
    Record a session status edge, and deliver the next held message once its turn has ended.

    Only a confirmed end (a completed turn, a failure, or an idle edge from a harness that
    does not mark finished turns) releases a held message: a quiet pane of a harness that
    does (claude-native, pi-native) leaves the turn open until a later confirmed idle ends it
    or the pane has stayed quiet for ``_QUIET_TTL_S``.
    """
    global _edges
    confirmed = turn_completed or status == "failed"
    if (
        confirmed
        and response_id is not None
        and _consumed.get(session_id) == response_id
        and status == "idle"
    ):
        return  # a retried report of a turn end already acted on
    _edges += 1
    edge = _edges
    relevant = session_id in _may_hold or session_id in _reserved
    if status == "running":
        _quiet.pop(session_id, None)
        if session_id in _reserved:
            _reserved[session_id] = (
                *_reserved[session_id][:1],
                math.inf,
                _reserved[session_id][2],
            )
        if relevant:
            _spawn(_persist_locked(session_id))
        return
    if status not in ("idle", "failed"):
        return
    if not confirmed:
        # Whether this ends the turn depends on the harness; a quiet native pane does not.
        # A server that has not seen the session yet asks the store whether it was running.
        if (
            previous in ("running", "waiting")
            or session_id in _quiet
            # A server that restarted mid-turn may have settled the stored status already.
            or (session_id in _reserved and _reserved[session_id][1] == math.inf)
            or (previous is None and _stored_running(session_id))
        ):
            _quiet.setdefault(session_id, time.time())
    elif status == "idle" and response_id is not None and relevant:
        _consumed[session_id] = response_id
    if not relevant:
        if confirmed:
            _quiet.pop(session_id, None)
        return
    _spawn(_settle_edge(session_id, confirmed, edge))


def _stored_running(session_id: str) -> bool:
    """Whether the store says the session was running, for a server that just started."""
    store = _store
    if store is None:
        return False
    try:
        conv = store.get_conversation(session_id)
    except Exception:
        _logger.warning("Could not read the status of %s", session_id, exc_info=True)
        return False
    return conv is not None and conv.live_status == "running"


async def _persist_locked(session_id: str) -> None:
    async with session_lock(session_id):
        await _persist(session_id)


async def _settle_edge(session_id: str, confirmed: bool, edge: int) -> None:
    async with session_lock(session_id):
        if not confirmed:
            conv = await _get_conversation(session_id)
            if conv is not None and await asyncio.to_thread(_native, conv):
                await _persist(session_id)  # a quiet pane: the turn may still be running
                _wake_when_quiet_expires(session_id)
                return
        _quiet.pop(session_id, None)
        reservation = _reserved.get(session_id)
        if reservation is not None and reservation[0] < edge:
            # The edge came after the delivery was handed over: that turn is over.
            _reserved.pop(session_id, None)
        await _persist(session_id)
        await _drain_guarded(session_id)


async def _get_conversation(session_id: str) -> Conversation | None:
    store = _store
    if store is None:
        return None
    return await asyncio.to_thread(store.get_conversation, session_id)


def _spawn(coro: Coroutine[Any, Any, Any]) -> None:
    try:
        task = asyncio.get_running_loop().create_task(coro)
    except RuntimeError:
        coro.close()
        return
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


async def _held(
    store: ConversationStore, session_id: str, *, status: str | None = None
) -> list[ConversationItem]:
    """
    The session's saved queue_on_idle messages, oldest first.

    :param status: Only those in this state: ``"in_progress"`` (waiting), ``"incomplete"``
        (handed over, receipt pending) or ``"failed"``; ``None`` for all.
    """
    return [
        item
        for item in await asyncio.to_thread(store.list_pending_inputs, session_id)
        if is_idle_queued(item) and status in (None, item.status)
    ]


def _notice(item: ConversationItem) -> SubscriptionNotice | None:
    """What subscription notice *item* is, if it is one."""
    options = item.data.startup_options if isinstance(item.data, MessageData) else None
    return options.subscription_notice if options is not None else None


def _same_turn_end(
    waiting: list[ConversationItem], notice: SubscriptionNotice | None
) -> ConversationItem | None:
    """The waiting turn-end notice that already covers *notice*, if any."""
    if notice is None or notice.turn_outcome is None:
        return None
    return next((item for item in waiting if _notice(item) == notice), None)


async def hold_or_admit(
    store: ConversationStore,
    session_id: str,
    conv: Conversation,
    event: SessionEventInput,
    *,
    user_id: str | None,
    headers: Headers,
    notice: SubscriptionNotice | None = None,
) -> ConversationItem | None:
    """
    Order a new message behind the ones already waiting, or let it through.

    Under the session's lock, a message is held when the session is busy or already holds
    an earlier one, so a later message never overtakes an earlier one. Otherwise the session
    is reserved for the message, ``None`` is returned and the caller delivers it now; the
    caller calls :func:`release_admission` if that fails before reaching the runner.

    :param notice: Set when the message is a subscription notice. A turn-end one joins a
        waiting one about the same target and outcome instead of being saved again: it is a
        wake to read the target's history, so one covers every turn that ended meanwhile.
    :returns: The saved held message, or ``None`` to deliver immediately.
    """
    async with session_lock(session_id):
        waiting = await _held(store, session_id, status="in_progress")
        if waiting or await is_busy(session_id, conv):
            saved = _same_turn_end(waiting, notice) or await enqueue(
                store, session_id, event, user_id=user_id, headers=headers, notice=notice
            )
        else:
            # Delivered now, so the session is spoken for until that turn ends: a message
            # sent before it reports running waits for it instead of joining it.
            _reserve(session_id)
            await _persist(session_id)
            _admitted.set(session_id)
            return None
    # The turn may have ended just as this was saved: look again once the lock is free.
    notify_idle(session_id)
    return saved


async def hold(
    store: ConversationStore,
    session_id: str,
    event: SessionEventInput,
    *,
    user_id: str | None,
    headers: Headers,
    factory_level_cap: int | None = None,
    factory_source_session_id: str | None = None,
    notice: SubscriptionNotice | None = None,
) -> ConversationItem:
    """
    Save a message that may not be delivered yet, whether or not the session is busy.

    A turn-end ``notice`` joins a waiting one, as in :func:`hold_or_admit`.
    """
    async with session_lock(session_id):
        waiting = await _held(store, session_id, status="in_progress")
        saved = _same_turn_end(waiting, notice) or await enqueue(
            store,
            session_id,
            event,
            user_id=user_id,
            headers=headers,
            notice=notice,
            factory_level_cap=factory_level_cap,
            factory_source_session_id=factory_source_session_id,
        )
    # The fence may have cleared as this was saved.
    notify_idle(session_id)
    return saved


def notify_fence_lifted() -> None:
    """Try every session holding messages again: each delivery checks its own tree's fence."""
    for session_id in list(_may_hold):
        notify_idle(session_id)


async def _fenced(session_id: str, conv: Conversation) -> bool:
    """Whether the burn-rate breaker fences *conv*'s tree, waking the queue when it expires."""
    from omnigent.server.circuit_breaker import get_circuit_breaker

    breaker = get_circuit_breaker()
    fence = await asyncio.to_thread(breaker.fence_for, conv) if breaker else None
    if fence is None:
        return False
    if _fence_wakes.get(session_id) != fence.expires_at:
        _fence_wakes[session_id] = fence.expires_at

        def wake() -> None:
            _fence_wakes.pop(session_id, None)
            notify_idle(session_id)

        # Past the expiry, since a timer may fire a clock tick early.
        _later(max(0.0, fence.expires_at - time.time()) + 0.1, wake)
    return True


async def release_admission() -> None:
    """Undo this request's reservation when its message did not reach the runner."""
    session_id = _admitted.get()
    if session_id is None:
        return
    _admitted.set(None)
    async with session_lock(session_id):
        if _reserved.pop(session_id, None) is not None:
            await _persist(session_id)
    notify_idle(session_id)


async def enqueue(
    store: ConversationStore,
    session_id: str,
    event: SessionEventInput,
    *,
    user_id: str | None,
    headers: Headers,
    notice: SubscriptionNotice | None = None,
    factory_level_cap: int | None = None,
    factory_source_session_id: str | None = None,
) -> ConversationItem:
    """Save *event* as a held message behind the ones already waiting for this session."""
    from omnigent.server.background_session_titles import background_session_titles_enabled
    from omnigent.server.routes._sessions.helpers import _build_new_item

    try:
        SessionStartupInput.model_validate(event.model_dump())
    except ValueError as exc:
        raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc
    item = _build_new_item(
        event, PENDING_INPUT_RESPONSE_ID, created_by=user_id, adopt_stable_id=True
    ).model_copy(update={"status": "in_progress"})
    if item.stable_id is not None:
        existing = await asyncio.to_thread(store.get_item, session_id, item.stable_id)
        if existing is not None:
            return existing
    item.data = item.data.model_copy(
        update={
            "startup_options": StartupInputOptions(
                model_override=event.model_override,
                tools=event.tools,
                background_titles_enabled=background_session_titles_enabled(headers),
                expires_at=event.expires_at,
                sender_session_id=event.sender_session_id,
                queue_on_idle=True,
                subscription_notice=notice,
                factory_level_cap=factory_level_cap,
                factory_source_session_id=factory_source_session_id,
            )
        }
    )
    _may_hold.add(session_id)
    saved = await asyncio.to_thread(store.append, session_id, [item])
    await asyncio.to_thread(store.set_labels, session_id, {QUEUE_LABEL: "1"})
    if session_id in _quiet or session_id in _reserved:
        await _persist(session_id)
        _wake_when_quiet_expires(session_id)
    return saved[0]


async def drop_subscription_notices(
    store: ConversationStore, subscriber_id: str, target_id: str
) -> None:
    """Drop the notices about *target_id* still waiting for a session that stopped watching it."""
    # No lock: a hand-over in progress holds it for long, and it and this both claim the row
    # by its state, so only one of them gets it.
    for item in await _held(store, subscriber_id, status="in_progress"):
        notice = _notice(item)
        if notice is not None and notice.target_id == target_id:
            await _transition(store, subscriber_id, item.id, expected="in_progress", status=None)
    notify_idle(subscriber_id)


async def drop_handed_over(session_id: str, pending_ids: Iterable[str]) -> None:
    """
    Drop the saved copies of handed-over messages that need no receipt any more.

    For ones cancelled by an interrupt, or settled by a mirror that could not be told apart:
    the in-memory queue drains those without a record, so the saved row must not outlive them.
    """
    store, dropped = _store, set(pending_ids)
    if store is None or not dropped:
        return
    changed = False
    for item in await _held(store, session_id, status="incomplete"):
        if pending_inputs.make_pending_id(session_id, item.id) in dropped:
            if await _transition(store, session_id, item.id, expected="incomplete", status=None):
                changed = True
    if changed:
        notify_idle(session_id)


async def snapshot(
    store: ConversationStore, session_id: str
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """
    Render the session's held messages for its snapshot, so waiting is never invisible.

    :returns: ``(queued, failed)``, shaped like the saved startup inputs of a snapshot.
    """
    queued: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    for item in await _held(store, session_id):
        entry = {
            "pending_id": pending_inputs.make_pending_id(session_id, item.id),
            "content": input_content(item),
            **({"created_by": item.created_by} if item.created_by else {}),
        }
        (failed if item.status == "failed" else queued).append(entry)
    return queued, failed


def notify_idle(session_id: str) -> None:
    """Deliver the session's next held message, if any, in the background."""
    if _app is None or _store is None or _dispatch is None:
        return
    _spawn(drain(session_id))


async def drain(session_id: str) -> bool:
    """
    Deliver the oldest held message if the session is idle.

    One message per call: delivering it reserves the session for that turn, and the turn's
    own end delivers the next. Calls for one session run one at a time, so a turn ending as
    a message is queued, or two edges at once, never deliver a message twice, out of order,
    or into a turn that is already starting.

    :returns: Whether a message was delivered.
    """
    async with session_lock(session_id):
        return await _drain_guarded(session_id)


async def _drain_guarded(session_id: str) -> bool:
    store, dispatch, app = _store, _dispatch, _app
    if store is None or dispatch is None or app is None:
        return False
    try:
        return await _drain_locked(store, dispatch, app, session_id)
    except Exception:
        _logger.warning(
            "Could not deliver a held message to %s",
            session_id,
            exc_info=True,
            extra={"session_id": session_id},
        )
        return False


def _recoverable(exc: Exception) -> bool:
    """Whether *exc* says the runner could not be reached, so sending again may work."""
    if isinstance(exc, OmnigentError):
        return exc.code in (ErrorCode.RUNNER_UNAVAILABLE, ErrorCode.HOST_OFFLINE)
    return isinstance(exc, (httpx.HTTPError, ConnectionError, TimeoutError))


def _retry_later(session_id: str) -> None:
    attempt = _retries.get(session_id, 0) + 1
    if attempt > _MAX_RETRIES:
        # Left saved: the next idle edge or a restart tries it again.
        _retries.pop(session_id, None)
        return
    _retries[session_id] = attempt
    _later(min(2.0 ** (attempt - 1), _MAX_RETRY_DELAY_S), lambda: notify_idle(session_id))


async def _transition(
    store: ConversationStore, session_id: str, item_id: str, *, expected: str, status: str | None
) -> bool:
    """Move a saved message from *expected* to *status* (``None`` deletes it), if still there."""
    return await asyncio.to_thread(
        store.transition_pending_input, session_id, item_id, expected=expected, status=status
    )


async def _fail(store: ConversationStore, session_id: str, item_id: str) -> None:
    await _transition(store, session_id, item_id, expected="in_progress", status="failed")


async def _await_receipt(
    store: ConversationStore,
    session_id: str,
    item: ConversationItem,
    response: dict[str, bool | str] | None = None,
) -> None:
    """
    Settle a message just handed over, or bound the wait for its transcript echo.

    :param response: What the dispatch answered; ``None`` when it failed after the hand-over.
    """
    if response is not None and not response.get("pending_id") and not response.get("item_id"):
        await commit_unechoed_input(store, session_id, item)
        return
    _expire_later(session_id, [item.id])


def _expire_later(session_id: str, item_ids: list[str]) -> None:
    _later(RECEIPT_TIMEOUT_S, lambda: _spawn(_expire_unconfirmed(session_id, item_ids)))


async def _expire_unconfirmed(session_id: str, item_ids: list[str]) -> None:
    """Settle those of *item_ids* whose transcript echo never came, so they stop counting."""
    store = _store
    if store is None:
        return
    async with session_lock(session_id):
        try:
            await _settle_unconfirmed(store, session_id, item_ids)
        except Exception:
            _logger.warning(
                "Could not settle unconfirmed messages of %s",
                session_id,
                exc_info=True,
                extra={"session_id": session_id},
            )
            _expire_later(session_id, item_ids)
        await _drain_guarded(session_id)


async def _settle_unconfirmed(
    store: ConversationStore, session_id: str, item_ids: list[str]
) -> None:
    """Move unconfirmed messages into the transcript, followed by a note that says so."""
    from omnigent.server import turn_wedged
    from omnigent.server.routes.sessions import (
        _publish_external_conversation_item,
        _publish_input_consumed,
    )

    expired = [
        item
        for item in await _held(store, session_id, status="incomplete")
        if item.id in item_ids and isinstance(item.data, MessageData)
    ]
    if not expired:
        return
    turn_id = f"unconfirmed_{expired[0].id}"
    # ponytail: an echo that lands between that read and this append shows the message twice.
    *messages, note = await asyncio.to_thread(
        store.append,
        session_id,
        [
            *(
                NewConversationItem(
                    type=item.type,
                    response_id=turn_id,
                    data=item.data.model_copy(update={"startup_options": None}),
                    created_by=item.created_by,
                    stable_id=item.id,
                    replaces_pending_id=item.id,
                )
                for item in expired
            ),
            NewConversationItem(
                type="error",
                response_id=turn_id,
                stable_id=uuid.uuid5(
                    uuid.NAMESPACE_URL, f"unconfirmed-held-message:{session_id}:{expired[0].id}"
                ).hex,
                data=ErrorData(
                    source="execution",
                    code="native_prompt_not_recorded",
                    message=UNCONFIRMED_INPUT_NOTE,
                ),
            ),
        ],
    )
    for message in messages:
        pending_id = pending_inputs.make_pending_id(session_id, message.id)
        pending_inputs.resolve(session_id, pending_id)
        _publish_input_consumed(session_id, message, cleared_pending_id=pending_id)
    turn_wedged.clear_pending_if_empty(session_id)
    _publish_external_conversation_item(session_id, note)


async def _stop_holding(store: ConversationStore, session_id: str, *, failed: bool) -> None:
    """Clear the session's queue labels: nothing waits or awaits a receipt any more."""
    _may_hold.discard(session_id)
    with _suppress_missing():
        if failed:
            await asyncio.to_thread(store.set_labels, session_id, {FAILED_LABEL: "1"})
        await asyncio.to_thread(store.delete_label, session_id, QUEUE_LABEL)
        await asyncio.to_thread(store.delete_label, session_id, STATE_LABEL)


async def _drain_locked(
    store: ConversationStore, dispatch: StartupDispatch, app: Any, session_id: str
) -> bool:
    while True:
        conv = await asyncio.to_thread(store.get_conversation, session_id)
        if conv is None:
            _may_hold.discard(session_id)
            return False
        held = await _held(store, session_id)
        waiting = [item for item in held if item.status == "in_progress"]
        if not waiting:
            if not any(item.status == "incomplete" for item in held):
                # Forgets a reservation or a quiet pane that has run out.
                await is_busy(session_id, conv)
                if session_id not in _quiet and session_id not in _reserved:
                    await _stop_holding(store, session_id, failed=bool(held))
            return False
        _may_hold.add(session_id)
        if conv.archived or await _fenced(session_id, conv) or await is_busy(session_id, conv):
            return False
        item = waiting[0]
        data = item.data
        assert isinstance(data, MessageData)
        options = data.startup_options
        notice = _notice(item)
        if notice is not None and not await asyncio.to_thread(
            store.has_session_subscription, session_id, notice.target_id
        ):
            # Unsubscribed as the notice was being saved, or the target is gone.
            await _transition(store, session_id, item.id, expected="in_progress", status=None)
            continue
        reason = await message_drop_reason(
            store,
            options.expires_at if options else None,
            options.sender_session_id if options else None,
        )
        if reason is not None:
            if (
                await _transition(store, session_id, item.id, expected="in_progress", status=None)
                and options
                and options.sender_session_id
            ):
                await report_dropped_message(
                    app,
                    store,
                    session_id,
                    options.sender_session_id,
                    message_text(data.model_dump()),
                    reason,
                )
            continue
        context = startup_input_context(app, item)
        event = startup_input_event(item, delivery="steer")
        # Reserved before the hand-over, so a second trigger cannot start a message in this turn.
        _reserve(session_id)
        await _persist(session_id)
        try:
            response = await dispatch(context, session_id, event)
            if response.get("denied"):
                raise ValueError(str(response.get("reason", "Input denied by policy")))
        except Exception as exc:
            _logger.warning(
                "Held message %s for %s could not be delivered",
                item.id,
                session_id,
                exc_info=True,
                extra={"session_id": session_id},
            )
            if context.submitted:
                # Handed over: never sent again, its receipt settles the row.
                await _await_receipt(store, session_id, item)
                return True
            _reserved.pop(session_id, None)
            await _persist(session_id)
            if await _fenced(session_id, conv):
                return False  # fenced during the hand-over: kept until the fence clears
            if _recoverable(exc):
                _retry_later(session_id)  # kept in order, to go out when the runner is back
                return False
            await _fail(store, session_id, item.id)
            continue
        _retries.pop(session_id, None)
        if not context.submitted:
            # Accepted without being sent (e.g. dropped): it must not block the ones behind.
            _reserved.pop(session_id, None)
            await _persist(session_id)
            await _fail(store, session_id, item.id)
            continue
        await _await_receipt(store, session_id, item, response)
        return True


def _suppress_missing() -> Any:
    return contextlib.suppress(ConversationNotFoundError)


def start_resume() -> None:
    """Start :func:`resume_after_restart` in the background."""
    _spawn(resume_after_restart())


def cancel_tasks() -> None:
    """Request cancellation of every background task owned by the idle queue."""
    for task in list(_tasks):
        task.cancel()


async def shutdown() -> None:
    """Cancel and await every background task owned by the idle queue."""
    tasks = list(_tasks)
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    _tasks.clear()


def _labelled_ids(store: ConversationStore) -> list[str]:
    """Every session labelled as holding messages: the store's default page is too small."""
    return store.list_conversation_ids_by_label(QUEUE_LABEL, "1", limit=2**31 - 1)


async def resume_after_restart() -> None:
    """Find the sessions a restart left holding messages, and deliver to those now idle."""
    store = _store
    if store is None:
        return
    try:
        ids = await asyncio.to_thread(_labelled_ids, store)
    except Exception:
        _logger.warning("Could not look for held messages after a restart", exc_info=True)
        return
    for session_id in ids:
        await _resume(session_id)


async def _resume(session_id: str) -> None:
    """Restore the session's saved queue state, then deliver if it is idle."""
    from omnigent.server.routes._sessions.helpers import _session_status_cache

    store = _store
    if store is None:
        return
    # Marked before the lock, so a reconnect seeing the mark queues behind the restore.
    _may_hold.add(session_id)
    async with session_lock(session_id):
        conv = await asyncio.to_thread(store.get_conversation, session_id)
        if conv is not None:
            status = _session_status_cache.get(session_id, conv.live_status)
            if _restore(session_id, conv.labels, status):
                await _persist(session_id)
            unconfirmed = await _held(store, session_id, status="incomplete")
            if unconfirmed:
                _expire_later(session_id, [item.id for item in unconfirmed])
    notify_idle(session_id)


def notify_reconnected(convs: Iterable[Conversation]) -> None:
    """
    Try again for those of *convs* that hold messages: their runner or host is back.

    Retries give up after a while, and an idle session has no other trigger.
    """
    for conv in convs:
        if QUEUE_LABEL not in conv.labels:
            continue
        if conv.id in _may_hold:
            notify_idle(conv.id)
        else:
            # Not seen yet (a restart still resuming): its saved state must load first.
            _spawn(_resume(conv.id))


async def notify_host_reconnected(host_id: str) -> None:
    """:func:`notify_reconnected` for the sessions bound to *host_id*."""
    store = _store
    if store is None:
        return
    ids = await asyncio.to_thread(_labelled_ids, store)
    if not ids:
        return
    convs = await asyncio.to_thread(store.get_conversations, ids, include_detail_blobs=False)
    notify_reconnected(conv for conv in convs.values() if conv.host_id == host_id)
