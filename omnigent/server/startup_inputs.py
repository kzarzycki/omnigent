"""Accept startup messages into conversation history and recover them on the host's replica."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
import weakref
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from typing import Any, Literal
from uuid import NAMESPACE_URL, uuid4, uuid5

from starlette.datastructures import Headers

from omnigent.db.db_models import current_workspace_id
from omnigent.entities.conversation import (
    Conversation,
    ConversationItem,
    ErrorData,
    MessageData,
    NewConversationItem,
    SlashCommandData,
    StartupInputOptions,
)
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runtime import pending_inputs
from omnigent.server.host_registry import HostConnection, HostRegistry
from omnigent.server.scheduled.telemetry import (
    current_fire_stage,
    current_scheduled_run,
    log_delivery,
    log_prompt_sent,
    scheduled_run_scope,
    start_fire_stage,
)
from omnigent.server.schemas import SessionEventInput, SessionStartupInput
from omnigent.stores.conversation_store import (
    PENDING_INPUT_RESPONSE_ID,
    ConversationNotFoundError,
    ConversationStore,
)
from omnigent.stores.host_store import host_is_live
from omnigent.util.session_lifecycle import is_session_closed

_logger = logging.getLogger(__name__)
STARTUP_LABEL = "omnigent.startup"
_DROPPED_PREVIEW_CHARS = 200


def _startup_options(item: ConversationItem) -> StartupInputOptions | None:
    data = item.data
    return data.startup_options if isinstance(data, (MessageData, SlashCommandData)) else None


def is_idle_queued(item: ConversationItem) -> bool:
    """Whether *item* is a message held for its session to go idle, not a startup input."""
    options = _startup_options(item)
    return options is not None and options.queue_on_idle


async def _list_startup(store: ConversationStore, session_id: str) -> list[ConversationItem]:
    """The session's saved startup inputs, leaving out messages held for idle delivery."""
    items = await asyncio.to_thread(store.list_pending_inputs, session_id)
    return [item for item in items if not is_idle_queued(item)]


def _session_ended(conv: Conversation) -> bool:
    """Whether a session is closed, archived or failed, so its messages no longer matter."""
    return (
        conv.archived or is_session_closed(conv.labels, conv.title) or conv.live_status == "failed"
    )


# Terminal startup state of a launch withdrawn before it ran (a refused or
# superseded move). Nothing queues behind it, and an input admitted just before
# it was set settles itself when it sees it.
STARTUP_WITHDRAWN = "withdrawn"
# The move claim a startup was withdrawn or failed under. A move settles while
# it still holds the session, so a message held for it can be saved after; this
# tells that message the startup is settled, while a later move's claim, held
# before that move marks its own startup pending, isn't taken for it.
STARTUP_SETTLED_BY_LABEL = "omnigent.startup.settled_by"
_WITHDRAWN_INPUT_NOTE = (
    "The message wasn't sent: the sandbox launch it was waiting for was withdrawn. Send it again."
)
_FAILED_INPUT_NOTE = (
    "The message could not be delivered: the sandbox it was waiting for failed to launch."
)
# How long a submitted native input waits for its transcript echo before it stops
# holding back the messages behind it. The CLI can take a message without ever
# recording it (e.g. a slash command Claude Code answers only in its TUI), and then
# no echo comes. Matches the in-memory pending-input TTL.
RECEIPT_TIMEOUT_S = 600.0
UNCONFIRMED_INPUT_NOTE = (
    "The agent never confirmed it received this message. Check the terminal; "
    "if the agent didn't act on it, send it again."
)


def _settled_startup(conv: Conversation) -> str | None:
    """
    The terminal state a message saved now must settle with, if any.

    A withdrawn startup, or one a move failed, unless a later move has taken the
    session since. A create's failed launch is left to its own handling.
    """
    from omnigent.server.managed_hosts import is_move_claim

    state = conv.labels.get(STARTUP_LABEL)
    settled_by = conv.labels.get(STARTUP_SETTLED_BY_LABEL)
    if state == STARTUP_WITHDRAWN or (state == "failed" and settled_by is not None):
        if not is_move_claim(conv.runner_id) or conv.runner_id == settled_by:
            return state
    return None


def initial_input_id(session_id: str) -> str:
    """Stable identity for a create request's first input."""
    return uuid5(NAMESPACE_URL, f"initial-input:{session_id}").hex


def input_content(item: ConversationItem) -> list[dict[str, Any]]:
    """Render a saved message or skill invocation as a pending bubble."""
    data = item.data.model_dump()
    if item.type == "slash_command":
        return [
            {"type": "input_text", "text": f"/{data['name']} {data.get('arguments', '')}".strip()}
        ]
    return data.get("content", [])


async def restore_pending_inputs(store: ConversationStore, session_id: str) -> None:
    """
    Restore native receipt matching after an AP restart, without submitting again.

    Covers messages held for idle delivery too: once handed over they await the same receipt.
    """
    for item in await asyncio.to_thread(store.list_pending_inputs, session_id):
        if (
            item.status == "incomplete"
            and pending_inputs.pending_id_for_stable_id(session_id, item.id) is None
        ):
            options = (
                item.data.startup_options
                if isinstance(item.data, (MessageData, SlashCommandData))
                else None
            )
            sender_session_id = (
                item.data.sender_session_id if isinstance(item.data, MessageData) else None
            )
            pending_id = pending_inputs.record(
                session_id,
                input_content(item),
                stable_id=item.id,
                created_by=item.created_by,
                background_titles_enabled=bool(options and options.background_titles_enabled),
                sender_session_id=sender_session_id,
            )
            conv = await asyncio.to_thread(store.get_conversation, session_id)
            from omnigent.server import turn_wedged

            if conv is not None and conv.labels.get(STARTUP_LABEL) == "cancelled":
                pending_inputs.mark_interrupted(session_id, [pending_id])
                turn_wedged.clear_pending_if_empty(session_id)
            else:
                turn_wedged.record_pending_input(session_id)


async def commit_unechoed_input(
    store: ConversationStore, session_id: str, item: ConversationItem
) -> None:
    """Settle a submitted input no transcript will echo, e.g. a native overlay such as /btw."""
    from omnigent.server.routes.sessions import _build_new_item, _publish_input_consumed

    receipt = _build_new_item(
        startup_input_event(item), "startup_command", created_by=item.created_by
    ).model_copy(update={"stable_id": item.id, "replaces_pending_id": item.id})
    [saved] = await asyncio.to_thread(store.append, session_id, [receipt])
    _publish_input_consumed(
        session_id,
        saved,
        cleared_pending_id=pending_inputs.make_pending_id(session_id, item.id),
    )


@dataclass
class StartupInputContext:
    """The accepted sender's identity, independent of the browser's lifetime."""

    app: Any
    headers: Headers
    user_id: str | None
    input_id: str
    submitted: bool = False

    async def is_disconnected(self) -> bool:
        return False

    async def claim(self, store: ConversationStore, session_id: str) -> bool:
        # Leave the row queued throughout launch, authorization and policy checks.
        # A submitted native input is never replayed without its transcript receipt.
        start_fire_stage("input_claim", session_id=session_id)
        self.submitted = await asyncio.to_thread(
            store.transition_pending_input,
            session_id,
            self.input_id,
            expected="in_progress",
            status="incomplete",
        )
        if self.submitted:
            start_fire_stage("prompt_send", session_id=session_id)
        return self.submitted


StartupDispatch = Callable[
    [StartupInputContext, str, SessionEventInput], Coroutine[Any, Any, dict[str, bool | str]]
]


_services: weakref.WeakSet[ManagedStartupInputs] = weakref.WeakSet()


def startup_input_context(app: Any, item: ConversationItem) -> StartupInputContext:
    """The context a saved input is delivered under: its saver's identity and title setting."""
    options = _startup_options(item)
    return StartupInputContext(
        app,
        Headers(
            {
                "x-omnigent-background-session-titles": "on"
                if options and options.background_titles_enabled
                else "off",
            }
        ),
        item.created_by,
        item.id,
    )


def startup_input_event(
    item: ConversationItem, *, delivery: Literal["queue_on_idle", "steer"] | None = None
) -> SessionEventInput:
    """The event that delivers a saved input, keeping its id so the saved row is replaced."""
    options = _startup_options(item)
    return SessionEventInput(
        type=item.type,
        data={**item.data.model_dump(exclude={"startup_options"}), "stable_id": item.id},
        model_override=options.model_override if options else None,
        tools=options.tools if options else None,
        delivery=delivery,
    )


def wake_startup_worker(host_id: str) -> None:
    """Prompt a running host worker to look for the next saved input now."""
    key = (current_workspace_id(), host_id)
    for service in _services:
        entry = service._workers.get(key)
        if entry is not None:
            entry[2].set()


def message_text(data: dict[str, Any]) -> str:
    """The text blocks of a message payload, joined."""
    return " ".join(
        block["text"]
        for block in data.get("content", [])
        if isinstance(block, dict) and isinstance(block.get("text"), str)
    )


async def message_drop_reason(
    conversations: ConversationStore, expires_at: float | None, sender_session_id: str | None
) -> str | None:
    """Why a message with these lifecycle fields must not be delivered, if it must not."""
    if expires_at is not None and expires_at <= time.time():
        return "expired"
    if sender_session_id is not None:
        sender = await asyncio.to_thread(conversations.get_conversation, sender_session_id)
        if sender is None or _session_ended(sender):
            return "sender ended"
    return None


async def report_dropped_message(
    app: Any,
    conversations: ConversationStore,
    session_id: str,
    sender_session_id: str,
    text: str,
    reason: str,
) -> None:
    """Tell the sender's parent (or a live parentless sender) what was dropped."""
    _logger.info("Dropped message for session %s: %s", session_id, reason)
    sender = await asyncio.to_thread(conversations.get_conversation, sender_session_id)
    if sender is None:
        return
    target_id = sender.parent_conversation_id or (None if _session_ended(sender) else sender.id)
    if target_id is None:
        return
    notice = (
        f"[System: A message from session {sender.id} to session {session_id} was not "
        f"delivered ({reason}). It began: {text[:_DROPPED_PREVIEW_CHARS]!r}]"
    )
    from omnigent.server.routes._sessions.orchestration import _wake_parent_for_blocked_child

    try:
        woke = await _wake_parent_for_blocked_child(
            target_id,
            sender,
            notice,
            conversation_store=conversations,
            runner_router=getattr(app.state, "runner_router", None),
            agent_store=getattr(app.state, "agent_store", None),
        )
        if woke:
            return
        # No runner to wake: keep the event in the recipient's history instead.
        await asyncio.to_thread(
            conversations.append,
            target_id,
            [
                NewConversationItem(
                    type="message",
                    response_id=f"dropped_{uuid4().hex}",
                    data=MessageData(
                        role="user", content=[{"type": "input_text", "text": notice}]
                    ),
                )
            ],
        )
    except Exception:
        _logger.exception("Unable to report dropped message for session %s", session_id)


class ManagedStartupInputs:
    """Recover pending conversation items on the replica connected to their host."""

    def __init__(self, conversations: ConversationStore, hosts: HostRegistry) -> None:
        self.conversations = conversations
        self.hosts = hosts
        _services.add(self)
        self.dispatch: StartupDispatch | None = None
        self._workers: dict[
            tuple[int, str], tuple[HostConnection, asyncio.Task[None], asyncio.Event]
        ] = {}
        self._deliveries: dict[tuple[int, str], asyncio.Task[Any]] = {}
        self._receipt_watches: set[asyncio.Task[None]] = set()

    async def enqueue(
        self,
        session_id: str,
        event: SessionEventInput,
        *,
        user_id: str | None,
        headers: Headers,
        first: bool = True,
    ) -> ConversationItem:
        from omnigent.server.background_session_titles import background_session_titles_enabled
        from omnigent.server.routes._sessions.helpers import (
            _build_new_item,
            _stable_id_reuse_is_exact_retry,
        )

        try:
            SessionStartupInput.model_validate(event.model_dump())
        except ValueError as exc:
            raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc
        raw_id = event.data.get("stable_id")
        input_id = (
            initial_input_id(session_id)
            if first
            else (
                raw_id
                if isinstance(raw_id, str) and re.fullmatch(r"[0-9a-f]{32}", raw_id)
                else uuid4().hex
            )
        )
        if event.type == "slash_command":
            event = event.model_copy(
                update={"data": {"agent": "pending", "arguments": "", **event.data}}
            )
        item = _build_new_item(event, PENDING_INPUT_RESPONSE_ID, created_by=user_id).model_copy(
            update={"stable_id": input_id, "status": "in_progress"}
        )
        item.data = item.data.model_copy(
            update={
                "startup_options": StartupInputOptions(
                    model_override=event.model_override,
                    tools=event.tools,
                    background_titles_enabled=background_session_titles_enabled(headers),
                    scheduled_run=current_scheduled_run(),
                    expires_at=event.expires_at,
                    sender_session_id=event.sender_session_id,
                )
            }
        )
        saved = await asyncio.to_thread(self.conversations.append, session_id, [item])
        if saved[0].deduplicated and not _stable_id_reuse_is_exact_retry(saved[0], item):
            raise OmnigentError(
                "This input id already belongs to a different message", code=ErrorCode.CONFLICT
            )
        failed_on_enqueue = False
        if first:
            await asyncio.to_thread(
                self.conversations.set_labels, session_id, {STARTUP_LABEL: "pending"}
            )
        else:
            conv = await asyncio.to_thread(self.conversations.get_conversation, session_id)
            settled = _settled_startup(conv) if conv is not None else None
            if settled is not None:
                # Settled after this was admitted, possibly after the settlement
                # failed what it saw: settle this input the same way.
                if await asyncio.to_thread(
                    self.conversations.transition_pending_input,
                    session_id,
                    saved[0].id,
                    expected="in_progress",
                    status="failed",
                ):
                    failed_on_enqueue = True
                    withdrawn = settled == STARTUP_WITHDRAWN
                    await self._report_failure(
                        session_id,
                        "launch_withdrawn" if withdrawn else "launch_failed",
                        _WITHDRAWN_INPUT_NOTE if withdrawn else _FAILED_INPUT_NOTE,
                        publish_status=False,
                    )
            elif conv is not None and STARTUP_LABEL not in conv.labels:
                # The startup finished as this was saved; keep later messages behind it.
                await asyncio.to_thread(
                    self.conversations.set_labels, session_id, {STARTUP_LABEL: "ready"}
                )
        if not failed_on_enqueue:
            from omnigent.server import turn_wedged

            turn_wedged.record_pending_input(session_id)
        return saved[0]

    async def record_launch_failure(
        self,
        session_id: str,
        reason: str | Callable[[], Awaitable[str]],
        *,
        move_claim: str | None = None,
    ) -> str:
        """
        Mark a failed launch on the session, for replicas without its tracker.

        No sandbox is left to deliver the saved inputs, so they are failed and
        the transcript says why. A deferred reason is resolved only after queued
        inputs are failed, so diagnostic I/O cannot race their delivery. Returns
        the resolved reason for callers recording the same failure elsewhere.

        :param move_claim: The claim of the move whose launch failed, which it
            still holds, or ``None`` for a create's launch.
        """
        undelivered = False
        labels = {STARTUP_LABEL: "failed"}
        if move_claim is not None:
            labels[STARTUP_SETTLED_BY_LABEL] = move_claim
        if await asyncio.to_thread(self.conversations.get_conversation, session_id) is not None:
            with contextlib.suppress(ConversationNotFoundError):
                await asyncio.to_thread(self.conversations.set_labels, session_id, labels)
            for item in await _list_startup(self.conversations, session_id):
                if item.status == "in_progress":
                    undelivered |= await asyncio.to_thread(
                        self.conversations.transition_pending_input,
                        session_id,
                        item.id,
                        expected="in_progress",
                        status="failed",
                    )
        reason = await reason() if callable(reason) else reason
        if undelivered:
            await self._report_failure(
                session_id,
                "launch_failed",
                f"The message could not be delivered: {reason[:1000]}",
            )
        return reason

    async def release_held_inputs(
        self, session_id: str, message: str, *, move_claim: str | None
    ) -> None:
        """
        Settle a startup whose launch won't happen, without failing the session.

        The session keeps running where it is (its old host, or one that took
        it before the sandbox was ready). Messages held for the sandbox were
        never sent: they are failed with *message* so the user can send them
        again. The startup becomes :data:`STARTUP_WITHDRAWN` first, so later
        messages reach that host and one admitted meanwhile settles itself.

        :param session_id: The session the launch was for.
        :param message: Transcript note for the held messages, e.g. why they
            weren't sent.
        :param move_claim: The claim of the move whose launch this was, or
            ``None`` for a create's launch.
        """
        labels = {STARTUP_LABEL: STARTUP_WITHDRAWN}
        if move_claim is not None:
            labels[STARTUP_SETTLED_BY_LABEL] = move_claim
        with contextlib.suppress(ConversationNotFoundError):
            await asyncio.to_thread(self.conversations.set_labels, session_id, labels)
        undelivered = False
        for item in await _list_startup(self.conversations, session_id):
            if item.status == "in_progress":
                undelivered |= await asyncio.to_thread(
                    self.conversations.transition_pending_input,
                    session_id,
                    item.id,
                    expected="in_progress",
                    status="failed",
                )
        if undelivered:
            await self._report_failure(
                session_id, "launch_withdrawn", message, publish_status=False
            )

    async def accepts(self, conv: Conversation, app: Any) -> bool:
        """Whether a new message must wait behind the session's startup."""
        from omnigent.server.managed_hosts import is_move_claim

        if is_move_claim(conv.runner_id):
            # A move onto a new sandbox holds the session from its claim until
            # the sandbox's runner replaces it: hold the message for the sandbox,
            # on any replica. A move that gives up settles what it held, then
            # releases the claim.
            return True
        state = conv.labels.get(STARTUP_LABEL)
        if state not in ("pending", "ready"):
            return False
        # A failed launch can't deliver anything; the message path reports why.
        # The tracker knows on the launching replica, the label everywhere.
        tracker = getattr(app.state, "managed_launches", None)
        launch = tracker.get(conv.id) if tracker is not None else None
        if launch is not None and launch.error is not None:
            return False
        if await self.has_undelivered(conv.id):
            return True
        if state != "pending":
            return False
        # Nothing is saved yet: hold the message only while the launch can
        # still deliver it. A bound host that is gone needs the message path's
        # relaunch instead.
        if launch is not None or conv.host_id is None:
            return True
        host_store = getattr(app.state, "host_store", None)
        host = (
            await asyncio.to_thread(host_store.get_host, conv.host_id)
            if host_store is not None
            else None
        )
        return host is not None and host_is_live(host)

    async def has_undelivered(self, session_id: str) -> bool:
        """Whether a saved input is still to be delivered (or confirmed) here."""
        return any(
            item.status in ("in_progress", "incomplete")
            for item in await _list_startup(self.conversations, session_id)
        )

    async def snapshot(self, session_id: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """
        Render the session's saved inputs for its snapshot.

        :param session_id: Session/conversation identifier.
        :returns: ``(queued, failed)``, each a list of
            ``{"pending_id", "content", "created_by"?}`` in submission order.
            ``failed`` holds inputs no launch or delivery could hand over, so
            clients can show them as undelivered instead of dropping them.
        """
        conv = await asyncio.to_thread(self.conversations.get_conversation, session_id)
        if conv is None or conv.labels.get(STARTUP_LABEL) == "cancelled":
            return [], []
        queued: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        for item in await _list_startup(self.conversations, session_id):
            entry = {
                "pending_id": pending_inputs.make_pending_id(session_id, item.id),
                "content": input_content(item),
                **({"created_by": item.created_by} if item.created_by else {}),
            }
            (failed if item.status == "failed" else queued).append(entry)
        return queued, failed

    def host_changed(self, app: Any, host_id: str) -> None:
        key = (current_workspace_id(), host_id)
        connection = self.hosts.get(host_id)
        existing = self._workers.get(key)
        if existing is not None:
            previous, worker, wake = existing
            if connection is previous and not worker.done():
                wake.set()
                return
            worker.cancel()
        if connection is None or not connection.registered_with_managed_token:
            return
        wake = asyncio.Event()

        async def serve() -> None:
            after = None
            delay = 0.25
            while self.hosts.get(host_id) is connection:
                busy = False
                try:
                    ids = await asyncio.to_thread(
                        self.conversations.list_host_conversation_ids, host_id, after=after
                    )
                    for session_id in ids:
                        if self.hosts.get(host_id) is not connection:
                            return
                        busy |= await self._recover_session(app, session_id, connection)
                    after = ids[-1] if len(ids) == 32 else None
                    delay = 0.25 if busy or after else min(delay * 2, 30.0)
                except Exception:
                    _logger.exception("Unable to recover startup messages on host %s", host_id)
                    after = None
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(wake.wait(), timeout=delay)
                wake.clear()

        task = asyncio.create_task(serve(), name=f"startup-inputs-{host_id}")
        self._workers[key] = (connection, task, wake)

        def remove_worker(done: asyncio.Task[None]) -> None:
            if self._workers.get(key, (None, None, None))[1] is done:
                self._workers.pop(key, None)

        task.add_done_callback(remove_worker)

    async def _recover_session(
        self, app: Any, session_id: str, connection: HostConnection
    ) -> bool:
        """Advance one session's startup here; return whether work is in flight."""
        conv = await asyncio.to_thread(self.conversations.get_conversation, session_id)
        if conv is None or conv.host_id != connection.host_id:
            return False
        from omnigent.server.managed_hosts import is_move_claim, move_claim_is_live

        if is_move_claim(conv.runner_id):
            # A move holds the session until its sandbox's runner replaces the
            # claim or the claim is handed over to this replica: nothing to deliver
            # or finish yet, and soon a runner to start.
            return move_claim_is_live(conv.runner_id)
        state = conv.labels.get(STARTUP_LABEL)
        if state == "failed":
            return False
        items = await _list_startup(self.conversations, session_id)
        if state != "cancelled":
            items = await self._drop_undeliverable(app, session_id, items)
        if state == "cancelled":
            if not items:
                await self._finish(session_id)
            return False
        # A refused input waits for an explicit retry without holding back the
        # ones behind it. One submitted to a native harness and awaiting its
        # transcript receipt still does: it may already have run.
        head = next((item for item in items if item.status != "failed"), None)
        if head is not None:
            # Delivered even without the label: a message saved while the label
            # was being cleared still belongs to this session's startup.
            key = (current_workspace_id(), session_id)
            if head.status == "in_progress" and key not in self._deliveries:
                task = asyncio.create_task(
                    self._deliver(app, session_id, head), name=f"startup-input-{session_id}"
                )
                self._deliveries[key] = task
            return head.status == "in_progress"
        if state == "pending" and conv.runner_id is None:
            # The launch bound this host on a replica without its tunnel, so it
            # could not start the runner; start it here.
            from omnigent.server.routes.sessions import _launch_runner_on_host

            attempt = await _launch_runner_on_host(
                conv, self.conversations, self.hosts, connection
            )
            if attempt.error or attempt.error_code:
                reason = attempt.error or attempt.error_code or "the host refused the launch"
                await self._report_failure(
                    session_id,
                    f"launch_{attempt.runner_id}",
                    f"The agent could not start on the sandbox: {reason[:1000]}",
                )
            return True
        if state is not None and not items:
            # A runner is bound and nothing is left to deliver.
            await self._finish(session_id)
        return False

    async def _finish(self, session_id: str) -> None:
        """Clear a drained session's startup state so later reads skip it."""
        await asyncio.to_thread(self.conversations.delete_label, session_id, STARTUP_LABEL)
        # An input saved while the label was being cleared must still be delivered.
        if await _list_startup(self.conversations, session_id):
            await asyncio.to_thread(
                self.conversations.set_labels, session_id, {STARTUP_LABEL: "ready"}
            )

    async def _deliver(self, app: Any, session_id: str, item: ConversationItem) -> None:
        options = (
            item.data.startup_options
            if isinstance(item.data, (MessageData, SlashCommandData))
            else None
        )
        with scheduled_run_scope(
            options.scheduled_run if options else None, session_id=session_id
        ):
            start_fire_stage("input_validation", session_id=session_id)
            await self._deliver_scoped(app, session_id, item)

    async def _deliver_scoped(self, app: Any, session_id: str, item: ConversationItem) -> None:
        if self.dispatch is None:
            return
        key = (current_workspace_id(), session_id)
        task = asyncio.current_task()
        assert task is not None
        if key in self._deliveries and self._deliveries[key] is not task:
            return
        self._deliveries[key] = task
        context: StartupInputContext | None = None
        sent = False
        dispatch_id = uuid4().hex
        try:
            conv = await asyncio.to_thread(self.conversations.get_conversation, session_id)
            current = await asyncio.to_thread(self.conversations.get_item, session_id, item.id)
            if (
                conv is None
                or conv.labels.get(STARTUP_LABEL) == "cancelled"
                or current is None
                or current.response_id != PENDING_INPUT_RESPONSE_ID
                or current.status != "in_progress"
            ):
                return
            if not await self._drop_undeliverable(app, session_id, [current]):
                return
            context = startup_input_context(app, item)
            event = startup_input_event(item)
            log_delivery(
                "scheduled_run_prompt_dispatch_started",
                session_id=session_id,
                input_id=item.id,
                dispatch_id=dispatch_id,
            )
            response = await self.dispatch(context, session_id, event)
            if response.get("denied"):
                raise ValueError(str(response.get("reason", "Input denied by policy")))
            if context.submitted:
                sent = True
                log_prompt_sent(session_id, input_id=item.id, dispatch_id=dispatch_id)
                start_fire_stage("post_delivery", session_id=session_id)
                if not response.get("pending_id") and not response.get("item_id"):
                    await commit_unechoed_input(self.conversations, session_id, item)
                elif pending_id := response.get("pending_id"):
                    watch = asyncio.create_task(
                        self._expire_unconfirmed(session_id, item.id, str(pending_id)),
                        name=f"startup-input-receipt-{session_id}",
                    )
                    self._receipt_watches.add(watch)
                    watch.add_done_callback(self._receipt_watches.discard)
                await asyncio.to_thread(
                    self.conversations.set_labels, session_id, {STARTUP_LABEL: "ready"}
                )
        except asyncio.CancelledError:
            log_delivery(
                "scheduled_run_prompt_dispatch_interrupted",
                session_id=session_id,
                failure_stage=current_fire_stage(),
                input_id=item.id,
                dispatch_id=dispatch_id,
                outcome="sent"
                if sent
                else "uncertain"
                if context and context.submitted
                else "not_sent",
            )
            raise
        except Exception as exc:
            if await self._waits_out_session_move(session_id, exc):
                return
            log_delivery(
                "scheduled_run_stage_failed",
                session_id=session_id,
                input_id=item.id,
                failure_stage="post_delivery" if sent else current_fire_stage(),
                dispatch_id=dispatch_id,
                outcome="sent"
                if sent
                else "uncertain"
                if context and context.submitted
                else "not_sent",
                exception_type=type(exc).__name__,
            )
            _logger.exception("Unable to deliver saved message for session %s", session_id)
            if context is None or not context.submitted:
                await asyncio.to_thread(
                    self.conversations.transition_pending_input,
                    session_id,
                    item.id,
                    expected="in_progress",
                    status="failed",
                )
            uncertain = bool(context and context.submitted)
            await self._report_failure(
                session_id,
                item.id,
                (
                    "Delivery could not be confirmed, so later messages wait behind it. "
                    "Check the terminal; if the agent never got it, press Stop, which "
                    "also clears the waiting messages, then send them again. "
                    if uncertain
                    else "The message is saved but could not be delivered. "
                )
                + str(exc)[:1000],
            )
        finally:
            self._deliveries.pop(key, None)

    async def _waits_out_session_move(self, session_id: str, exc: Exception) -> bool:
        """Whether *exc* refused delivery only while ``/clear`` moves the session.

        The input stays queued; the host worker delivers it once the move
        ends, as after any other transient wait.
        """
        from omnigent.server.routes._sessions.orchestration import _session_is_moving

        if not (
            isinstance(exc, OmnigentError)
            and exc.code == ErrorCode.CONFLICT
            and _session_is_moving(session_id)
        ):
            return False
        _logger.info("Saved message for session %s waits for /clear to finish", session_id)
        return True

    async def _drop_undeliverable(
        self, app: Any, session_id: str, items: list[ConversationItem]
    ) -> list[ConversationItem]:
        """Drop waiting inputs that expired or whose sender ended; return the rest."""
        kept: list[ConversationItem] = []
        for item in items:
            reason = (
                await self._undeliverable_reason(item) if item.status == "in_progress" else None
            )
            if reason is None:
                kept.append(item)
            elif await asyncio.to_thread(
                self.conversations.transition_pending_input,
                session_id,
                item.id,
                expected="in_progress",
                status=None,
            ):
                await self._notify_dropped(app, session_id, item, reason)
        return kept

    async def _undeliverable_reason(self, item: ConversationItem) -> str | None:
        options = _startup_options(item)
        if options is None:
            return None
        return await self.drop_reason(options.expires_at, options.sender_session_id)

    async def drop_reason(
        self, expires_at: float | None, sender_session_id: str | None
    ) -> str | None:
        return await message_drop_reason(self.conversations, expires_at, sender_session_id)

    async def _notify_dropped(
        self, app: Any, session_id: str, item: ConversationItem, reason: str
    ) -> None:
        options = _startup_options(item)
        if options is not None and options.sender_session_id is not None:
            await self.report_drop(
                app,
                session_id,
                options.sender_session_id,
                message_text({"content": input_content(item)}),
                reason,
            )

    async def report_drop(
        self, app: Any, session_id: str, sender_session_id: str, text: str, reason: str
    ) -> None:
        await report_dropped_message(
            app, self.conversations, session_id, sender_session_id, text, reason
        )

    async def _expire_unconfirmed(self, session_id: str, item_id: str, pending_id: str) -> None:
        """Fail a submitted input whose transcript echo never came, freeing the ones behind it."""
        await asyncio.sleep(RECEIPT_TIMEOUT_S)
        conv = await asyncio.to_thread(self.conversations.get_conversation, session_id)
        if conv is None or conv.labels.get(STARTUP_LABEL) == "cancelled":
            return
        # The echo replaces the row, so only an input still awaiting it changes here.
        if not await asyncio.to_thread(
            self.conversations.transition_pending_input,
            session_id,
            item_id,
            expected="incomplete",
            status="failed",
        ):
            return
        # Its queued bubble now renders from the failed row instead.
        pending_inputs.resolve(session_id, pending_id)
        from omnigent.server import turn_wedged

        turn_wedged.clear_pending_if_empty(session_id)
        await self._report_failure(
            session_id, f"unconfirmed_{item_id}", UNCONFIRMED_INPUT_NOTE, publish_status=False
        )
        if conv.host_id is not None:
            wake_startup_worker(conv.host_id)

    async def retry(self, session_id: str) -> bool:
        changed = False
        for item in await _list_startup(self.conversations, session_id):
            if item.status == "failed":
                changed |= await asyncio.to_thread(
                    self.conversations.transition_pending_input,
                    session_id,
                    item.id,
                    expected="failed",
                    status="in_progress",
                )
        return changed

    async def cancel(self, session_id: str) -> None:
        items = await _list_startup(self.conversations, session_id)
        conv = await asyncio.to_thread(self.conversations.get_conversation, session_id)
        if not items and (conv is None or conv.labels.get(STARTUP_LABEL) != "pending"):
            return
        await asyncio.to_thread(
            self.conversations.set_labels, session_id, {STARTUP_LABEL: "cancelled"}
        )
        key = (current_workspace_id(), session_id)
        task = self._deliveries.get(key)
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        for item in items:
            if item.status == "incomplete":
                pending_inputs.mark_interrupted(
                    session_id, [pending_inputs.make_pending_id(session_id, item.id)]
                )
            else:
                await asyncio.to_thread(
                    self.conversations.transition_pending_input,
                    session_id,
                    item.id,
                    expected=item.status,
                    status=None,
                )
        from omnigent.server import turn_wedged

        turn_wedged.clear_pending_if_empty(session_id)

    async def _report_failure(
        self, session_id: str, failure_id: str, message: str, *, publish_status: bool = True
    ) -> None:
        """Record a startup failure in the transcript and, by default, the session's status."""
        from omnigent.server.routes.sessions import _publish_sandbox_status, _publish_status

        if await asyncio.to_thread(self.conversations.get_conversation, session_id) is None:
            return

        await asyncio.to_thread(
            self.conversations.append,
            session_id,
            [
                NewConversationItem(
                    type="error",
                    response_id=f"startup_{failure_id}",
                    stable_id=uuid5(
                        NAMESPACE_URL, f"startup-failure:{session_id}:{failure_id}"
                    ).hex,
                    data=ErrorData(
                        source="execution", code="startup_input_failed", message=message
                    ),
                )
            ],
        )
        if publish_status:
            _publish_sandbox_status(session_id, "failed", message)
            _publish_status(session_id, "failed", failure_origin="startup_input_failed")

    async def shutdown(self) -> None:
        tasks = [
            *(task for _, task, _ in self._workers.values()),
            *self._deliveries.values(),
            *self._receipt_watches,
        ]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._workers.clear()
