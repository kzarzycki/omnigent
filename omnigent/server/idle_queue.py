"""Hold a message for a busy session and deliver it, in order, once the session goes idle.

A message sent with ``delivery="queue_on_idle"`` to a session that is mid-turn is saved
as a durable pending input (the same conversation-store rows startup inputs use, so it
survives a server restart) and is never pasted into the running turn. Each time the
session's turn settles, the oldest held message is delivered through the ordinary
message path as the next turn, and the next one waits for that turn to settle in turn.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from starlette.datastructures import Headers

from omnigent.entities.conversation import (
    ConversationItem,
    MessageData,
    StartupInputOptions,
)
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.schemas import SessionEventInput, SessionStartupInput
from omnigent.server.startup_inputs import (
    StartupDispatch,
    StartupInputContext,
    is_idle_queued,
    message_drop_reason,
    message_text,
    report_dropped_message,
)
from omnigent.stores.conversation_store import (
    PENDING_INPUT_RESPONSE_ID,
    ConversationNotFoundError,
    ConversationStore,
)

_logger = logging.getLogger(__name__)

# Marks a session that may hold messages, so a restart can find them without a scan.
QUEUE_LABEL = "omnigent.queue_on_idle"

_app: Any = None
_store: ConversationStore | None = None
_dispatch: StartupDispatch | None = None
# custom-lint: disable-next=workspace-scoped-cache -- keys are globally unique session ids
_locks: dict[str, asyncio.Lock] = {}
# custom-lint: disable-next=workspace-scoped-cache -- task objects
_tasks: set[asyncio.Task[Any]] = set()


def configure(app: Any, store: ConversationStore, dispatch: StartupDispatch | None) -> None:
    """Install the app, store and message dispatcher the drain delivers through."""
    global _app, _store, _dispatch
    _app, _store, _dispatch = app, store, dispatch


def is_busy(session_id: str, status: str | None) -> bool:
    """Whether a session's live status says a turn is in flight."""
    from omnigent.server.routes._sessions.helpers import _session_status_cache

    return _session_status_cache.get(session_id, status) == "running"


async def enqueue(
    store: ConversationStore,
    session_id: str,
    event: SessionEventInput,
    *,
    user_id: str | None,
    headers: Headers,
) -> ConversationItem:
    """Save *event* as a held message behind the ones already waiting for this session."""
    from omnigent.server.background_session_titles import background_session_titles_enabled
    from omnigent.server.routes._sessions.helpers import _build_new_item

    try:
        SessionStartupInput.model_validate(event.model_dump())
    except ValueError as exc:
        raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc
    item = _build_new_item(event, PENDING_INPUT_RESPONSE_ID, created_by=user_id).model_copy(
        update={"status": "in_progress"}
    )
    item.data = item.data.model_copy(
        update={
            "startup_options": StartupInputOptions(
                model_override=event.model_override,
                tools=event.tools,
                background_titles_enabled=background_session_titles_enabled(headers),
                expires_at=event.expires_at,
                sender_session_id=event.sender_session_id,
                queue_on_idle=True,
            )
        }
    )
    saved = await asyncio.to_thread(store.append, session_id, [item])
    await asyncio.to_thread(store.set_labels, session_id, {QUEUE_LABEL: "1"})
    return saved[0]


def notify_idle(session_id: str) -> None:
    """Deliver the session's next held message, if any, in the background."""
    if _app is None or _store is None or _dispatch is None:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    task = loop.create_task(drain(session_id), name=f"queue-on-idle-{session_id}")
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


async def drain(session_id: str) -> bool:
    """
    Deliver the oldest held message if the session is idle.

    One message per call: delivering it starts a turn, and that turn's own idle edge
    delivers the next. Calls for one session run one at a time, so a turn ending as a
    message is queued, or two edges at once, never deliver a message twice or out of order.

    :returns: Whether a message was delivered.
    """
    store, dispatch, app = _store, _dispatch, _app
    if store is None or dispatch is None or app is None:
        return False
    lock = _locks.setdefault(session_id, asyncio.Lock())
    async with lock:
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


async def _drain_locked(
    store: ConversationStore, dispatch: StartupDispatch, app: Any, session_id: str
) -> bool:
    while True:
        conv = await asyncio.to_thread(store.get_conversation, session_id)
        if conv is None:
            return False
        held = [
            item
            for item in await asyncio.to_thread(store.list_pending_inputs, session_id)
            if is_idle_queued(item)
        ]
        waiting = [item for item in held if item.status == "in_progress"]
        if not waiting:
            if not held:
                with _suppress_missing():
                    await asyncio.to_thread(store.delete_label, session_id, QUEUE_LABEL)
            return False
        if conv.archived or is_busy(session_id, conv.live_status):
            return False
        item = waiting[0]
        data = item.data
        assert isinstance(data, MessageData)
        options = data.startup_options
        reason = await message_drop_reason(
            store,
            options.expires_at if options else None,
            options.sender_session_id if options else None,
        )
        if reason is not None:
            if (
                await asyncio.to_thread(
                    store.transition_pending_input,
                    session_id,
                    item.id,
                    expected="in_progress",
                    status=None,
                )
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
        context = StartupInputContext(
            app,
            Headers(
                {
                    "x-omnigent-background-session-titles": "on"
                    if options and options.background_titles_enabled
                    else "off"
                }
            ),
            item.created_by,
            item.id,
        )
        event = SessionEventInput(
            type=item.type,
            data={**data.model_dump(exclude={"startup_options"}), "stable_id": item.id},
            model_override=options.model_override if options else None,
            tools=options.tools if options else None,
            delivery="steer",
        )
        try:
            response = await dispatch(context, session_id, event)
            if response.get("denied"):
                raise ValueError(str(response.get("reason", "Input denied by policy")))
        except Exception:
            _logger.warning(
                "Held message %s for %s could not be delivered",
                item.id,
                session_id,
                exc_info=True,
                extra={"session_id": session_id},
            )
            if not context.submitted:
                # Never sent: fail it so it neither blocks the messages behind it nor repeats.
                await asyncio.to_thread(
                    store.transition_pending_input,
                    session_id,
                    item.id,
                    expected="in_progress",
                    status="failed",
                )
                continue
        return context.submitted


def _suppress_missing() -> Any:
    import contextlib

    return contextlib.suppress(ConversationNotFoundError)


def start_resume() -> None:
    """Start :func:`resume_after_restart` in the background."""
    task = asyncio.get_running_loop().create_task(
        resume_after_restart(), name="queue-on-idle-resume"
    )
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


async def resume_after_restart() -> None:
    """Deliver held messages that a restart left behind, for sessions already idle."""
    store = _store
    if store is None:
        return
    try:
        ids = await asyncio.to_thread(store.list_conversation_ids_by_label, QUEUE_LABEL, "1")
    except Exception:
        _logger.warning("Could not look for held messages after a restart", exc_info=True)
        return
    for session_id in ids:
        notify_idle(session_id)
