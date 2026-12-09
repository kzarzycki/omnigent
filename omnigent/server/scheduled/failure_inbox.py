"""Tell a task's owner, and their supervisor session, that its scheduled runs fail.

A failed run otherwise leaves only a row in ``scheduled_task_runs``: a refused fire
starts no session, so nothing the task would do to report a failure runs. The store
passes every run it leaves ``failed`` or ``succeeded`` to :class:`RunFailureNotifier`
(``ScheduledTaskStore.run_finished_listener``), so every failure path reaches it.

- The first failed run of a task posts one Inbox card to its owner, naming the
  task, the error code and the error. Later failures rewrite that card in place
  (run count, last error, last time); the next succeeded run marks it done.
- When the card opens (posted, or reopened after it was done) the owner's live
  session labelled ``omni.role=cos`` gets one message. No such session: card only.
- A notify failure is logged; it never fails or retries the run.

The card is server-posted like the circuit breaker's (``srv:`` key), outside the
agent-only route and its per-session allowance.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime

from omnigent.entities import ScheduledTask, ScheduledTaskRun
from omnigent.process_logging import redact_log_text
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.server.inbox_dedupe import canonical_link
from omnigent.server.proactive_agent import PROACTIVE_AGENT_IDS
from omnigent.stores.inbox_item_store import (
    SERVER_ITEM_KEY_PREFIX,
    DuplicateInboxItemError,
    InboxItemStore,
    NewInboxItem,
)

logger = logging.getLogger(__name__)

CARD_TOPIC = "automation-failure"
CARD_KIND = "info"
SUPERVISOR_LABEL = ("omni.role", "cos")
# Runs read to count the current failure streak; a longer one shows as "50+".
_STREAK_WINDOW = 50
_CLOSED = ("done", "dismissed")
_ERROR_CHARS = 300

# Posts ``text`` into a session as a user message, acting as ``user_id``; never blocks.
SendMessage = Callable[[str, str | None, str], None]


def _error_detail(run: ScheduledTaskRun) -> str:
    """The run's error as the card and message show it: secrets redacted, bounded."""
    text = redact_log_text(run.error or "no error message")
    return text if len(text) <= _ERROR_CHARS else text[: _ERROR_CHARS - 1] + "…"


def card_key(task_id: str) -> str:
    """The Inbox dedupe key of a task's failure card, e.g. ``"srv:af1:<task id>"``."""
    return f"{SERVER_ITEM_KEY_PREFIX}af1:{task_id}"


class RunFailureNotifier:
    """Keep one failure card per task in its owner's Inbox, and tell the supervisor."""

    def __init__(
        self,
        inbox: InboxItemStore,
        tasks: object,
        conversations: object,
        *,
        single_user: bool,
        send_message: SendMessage | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        """
        :param inbox: The Inbox item store.
        :param tasks: The scheduled-task store, for the task and its recent runs.
        :param conversations: Finds the owner's supervisor session.
        :param single_user: The server runs without authentication; cards then go
            to the reserved local user.
        :param send_message: Posts the supervisor message; ``None`` sends none.
        :param clock: Epoch-seconds clock.
        """
        self._inbox = inbox
        self._tasks = tasks
        self._conversations = conversations
        self._single_user = single_user
        self._send_message = send_message
        self._clock = clock

    def __call__(self, run: ScheduledTaskRun) -> None:
        """Update the run's task card. Blocking (database); never raises."""
        try:
            task = self._tasks.get(run.scheduled_task_id)  # type: ignore[attr-defined]
            if task is None or task.agent_id in PROACTIVE_AGENT_IDS:
                # The proactive agent's task is framework-owned and hidden from users.
                return
            user = task.user_id or (RESERVED_USER_LOCAL if self._single_user else None)
            if user is None:
                return
            if run.status == "failed":
                self._failed(task, run, user)
            elif run.status == "succeeded":
                self._succeeded(task, user)
        except Exception:
            logger.warning(
                "could not update the failure card of scheduled task %s",
                run.scheduled_task_id,
                exc_info=True,
            )

    def _failed(self, task: ScheduledTask, run: ScheduledTaskRun, user: str) -> None:
        title, body = self._content(task, run)
        links: list[dict[str, object]] = []
        if run.conversation_id:
            links.append({"type": "session", "ref": run.conversation_id, "label": task.name[:200]})
        primary = canonical_link(links[0]) if links else None
        key = card_key(task.id)
        existing = self._inbox.get_by_dedupe_key(user, key)
        if existing is None:
            try:
                self._inbox.create(
                    NewInboxItem(
                        user_id=user,
                        # ponytail: a refused fire has no session, so the card falls back
                        # to the task's last session, else its id (a dead "posted from"
                        # link); a nullable source session would drop the fallback.
                        source_session_id=run.conversation_id
                        or task.last_run_conversation_id
                        or task.session_id
                        or task.id,
                        agent_id=task.agent_id,
                        kind=CARD_KIND,
                        title=title,
                        body_md=body,
                        links=links,
                        actions=[],
                        media=[],
                        primary_link=primary,
                        topic=CARD_TOPIC,
                        dedupe_key=key,
                    )
                )
            except DuplicateInboxItemError:
                # Another replica opened it first; it tells the supervisor.
                existing = self._inbox.get_by_dedupe_key(user, key)
                if existing is None:
                    raise
            else:
                self._tell_supervisor(user, task, run)
                return
        self._inbox.replace_content(
            existing.id,
            user,
            title=title,
            body_md=body,
            links=links,
            actions=[],
            media=[],
            primary_link=primary,
            reopen=False,
        )
        # Decided under the card's row lock, so concurrent failures tell it once.
        if self._inbox.reopen_if_closed(existing.id, user):
            self._tell_supervisor(user, task, run)

    def _succeeded(self, task: ScheduledTask, user: str) -> None:
        item = self._inbox.get_by_dedupe_key(user, card_key(task.id))
        if item is not None and item.status not in _CLOSED:
            self._inbox.update(
                item.id, user, status="done", resolution="already_done", now=int(self._clock())
            )

    def _content(self, task: ScheduledTask, run: ScheduledTaskRun) -> tuple[str, str]:
        runs, _ = self._tasks.list_runs(task.id, limit=_STREAK_WINDOW)  # type: ignore[attr-defined]
        streak = 0
        for earlier in runs:
            if earlier.status == "succeeded":
                break
            streak += earlier.status == "failed"
        count = f"{streak}+" if streak >= _STREAK_WINDOW else str(max(streak, 1))
        at = datetime.fromtimestamp(run.finished_at or self._clock(), UTC)
        title = f"Automation failing: {task.name}"[:200]
        code = run.error_code or "unknown"
        body = (
            f"**{task.name}** failed with `{code}`: {_error_detail(run)}\n\n"
            f"Failed runs in a row: {count}. Last failure: {at:%Y-%m-%d %H:%M} UTC."
        )
        return title, body

    def _tell_supervisor(self, owner: str, task: ScheduledTask, run: ScheduledTaskRun) -> None:
        if self._send_message is None:
            return
        try:
            session_id = self._supervisor_session(owner)
            if session_id is not None:
                text = (
                    f"[System: automation {task.name!r} ({task.id}) failed with "
                    f"{run.error_code or 'unknown'}: {_error_detail(run)}. "
                    "Its Inbox card tracks further failures.]"
                )
                self._send_message(session_id, owner, text)
        except Exception:
            logger.warning("could not tell the supervisor session of %s", owner, exc_info=True)

    def _supervisor_session(self, owner: str) -> str | None:
        """The owner's most recently updated live session labelled ``omni.role=cos``."""
        # An owner-level grant, not the attribution lookup: a shared session is not theirs.
        ids = self._conversations.list_conversation_ids_by_label(  # type: ignore[attr-defined]
            *SUPERVISOR_LABEL, owned_by=owner, limit=1
        )
        return ids[0] if ids else None


def threadsafe_sender(
    post: Callable[[str, str | None, str], Awaitable[object]], loop: asyncio.AbstractEventLoop
) -> SendMessage:
    """Wrap the server's async message poster so any thread can start a post without waiting.

    The post runs on *loop* in a copy of the caller's context (workspace, auth mode).
    """

    def send(session_id: str, user_id: str | None, text: str) -> None:
        async def deliver() -> None:
            await post(session_id, user_id, text)

        def log_failure(done: concurrent.futures.Future[None]) -> None:
            if not done.cancelled() and done.exception() is not None:
                logger.warning(
                    "could not message supervisor session %s",
                    session_id,
                    exc_info=done.exception(),
                )

        asyncio.run_coroutine_threadsafe(deliver(), loop).add_done_callback(log_failure)

    return send
