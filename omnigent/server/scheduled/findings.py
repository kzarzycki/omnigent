"""Turn what a scheduled run reports with ``sys_session_keep`` into its owner's Inbox cards.

The tool writes each report as a label on the run's session (see
:func:`~omnigent.tools.builtins.session_keep.keep_labels`). When the run's turn ends
:meth:`FindingRecorder.settle` moves those labels onto cards and deletes each label once
its card is stored, so a label still there is a finding no card shows yet and the
session must stay visible.

- One card per (task, finding key). A run that reports an open finding again updates its
  card: count, last time, reason, and a link to the run. An unnamed finding gets a key
  of its own per run, so it never replaces another.
- A run can close a finding by key. In a ``finding_mode="state"`` task, a run that
  succeeds without reporting anything also closes the task's open ones.

Cards are rows in this server's own database. Nothing here calls another service, so
what a personal task finds never leaves it.
"""

from __future__ import annotations

import hashlib
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from omnigent.entities import Conversation, ScheduledTask
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.server.inbox_dedupe import canonical_link
from omnigent.stores.conversation_store import (
    FINDING_LABEL_PREFIX,
    KEEP_LABEL_KEY,
    SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY,
    ConversationStore,
)
from omnigent.stores.inbox_item_store import SERVER_ITEM_KEY_PREFIX, InboxItemStore, NewInboxItem
from omnigent.tools.builtins.session_keep import FINDING_CLOSE, FINDING_KEEP

logger = logging.getLogger(__name__)

CARD_TOPIC = "automation-finding"
CARD_KIND = "info"
_TITLE_CHARS = 200


@dataclass(frozen=True)
class SettledFindings:
    """What a run reported, and whether all of it is on cards.

    :param kept: The run reported at least one finding.
    :param stored: Every report and close is stored; ``False`` leaves the rest on the
        session's labels.
    """

    kept: bool
    stored: bool


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:32]


def task_key_prefix(task_id: str) -> str:
    """The Inbox dedupe key prefix every finding of a task shares."""
    # Hashed: a deployment's task IDs can be as long as the key column.
    return f"{SERVER_ITEM_KEY_PREFIX}fnd1:{_digest(task_id)}:"


def card_key(task_id: str, finding_key: str) -> str:
    """The Inbox dedupe key of one finding's card."""
    return task_key_prefix(task_id) + _digest(finding_key)


def has_unstored_findings(labels: dict[str, str]) -> bool:
    """Whether a session holds a report that is not on a card yet."""
    return any(key.startswith(FINDING_LABEL_PREFIX) for key in labels)


class FindingRecorder:
    """Move a run's reported findings from its session's labels onto Inbox cards."""

    def __init__(
        self,
        inbox: InboxItemStore,
        conversations: ConversationStore,
        *,
        single_user: bool,
        enabled: Callable[[str], bool] = lambda _user_id: True,
        clock: Callable[[], float] = time.time,
    ) -> None:
        """
        :param inbox: The Inbox item store.
        :param conversations: Holds the run's session and its labels.
        :param single_user: The server runs without authentication; cards then go
            to the reserved local user.
        :param enabled: Whether a user's Inbox shows cards. When it doesn't, findings
            stay on their sessions, which stay visible.
        :param clock: Epoch-seconds clock.
        """
        self._inbox = inbox
        self._conversations = conversations
        self._single_user = single_user
        self._enabled = enabled
        self._clock = clock

    def settle(
        self, task: ScheduledTask, run_id: str, conv: Conversation, *, run_succeeded: bool
    ) -> SettledFindings:
        """Store what the run reported. Blocking (database); never raises.

        :param task: The run's task.
        :param run_id: The run that reported it.
        :param conv: The run's session, read after its turn ended.
        :param run_succeeded: The run just ended ``succeeded``, so reporting nothing
            means it found nothing.
        """
        reports = {
            key.removeprefix(FINDING_LABEL_PREFIX): value
            for key, value in conv.labels.items()
            if key.startswith(FINDING_LABEL_PREFIX)
        }
        kept = any(not value.startswith(FINDING_CLOSE) for value in reports.values())
        if run_succeeded and not kept and KEEP_LABEL_KEY in conv.labels:
            # A runner older than finding keys writes only the reason.
            reports[""] = FINDING_KEEP + conv.labels[KEEP_LABEL_KEY]
            kept = True
        closes_all = run_succeeded and not kept and task.finding_mode == "state"
        if not reports and not closes_all:
            return SettledFindings(kept=False, stored=True)
        try:
            user = task.user_id or (RESERVED_USER_LOCAL if self._single_user else None)
            if user is None or not self._enabled(user):
                return SettledFindings(kept, stored=False)
            now = int(self._clock())
            for key, value in reports.items():
                if value.startswith(FINDING_CLOSE):
                    self._inbox.close_findings(user, card_key(task.id, key), now=now)
                else:
                    reason = value.removeprefix(FINDING_KEEP)
                    self._report(task, run_id, conv, user, key, reason, now)
                self._conversations.delete_label(conv.id, FINDING_LABEL_PREFIX + key)
            if closes_all:
                self._inbox.close_findings(user, task_key_prefix(task.id), now=now, mode="state")
        except Exception:
            logger.warning(
                "could not store the findings of scheduled task %s; its run's session %s "
                "stays visible",
                task.id,
                conv.id,
                exc_info=True,
            )
            return SettledFindings(kept, stored=False)
        return SettledFindings(kept, stored=True)

    def _report(
        self,
        task: ScheduledTask,
        run_id: str,
        conv: Conversation,
        user: str,
        key: str,
        reason: str,
        now: int,
    ) -> None:
        if not key:
            key = f"run:{conv.id}"
            if conv.labels.get(SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY, run_id) != run_id:
                # A later run in a session the task continues.
                key = f"{key}:{run_id}"

        def body(finding: dict[str, Any]) -> str:
            first, last = (
                f"{datetime.fromtimestamp(finding[at], UTC):%Y-%m-%d %H:%M} UTC"
                for at in ("first_seen_at", "last_seen_at")
            )
            if finding["count"] == 1:
                return f"{reason}\n\nReported by **{task.name}** at {last}."
            return (
                f"{reason}\n\nReported by {finding['count']} runs of **{task.name}**. "
                f"First: {first}. Last: {last}."
            )

        link: dict[str, Any] = {"type": "session", "ref": conv.id, "label": task.name[:200]}
        self._inbox.report_finding(
            NewInboxItem(
                user_id=user,
                source_session_id=conv.id,
                agent_id=task.agent_id,
                kind=CARD_KIND,
                title=f"{task.name}: {reason}"[:_TITLE_CHARS],
                body_md="",
                links=[link],
                actions=[],
                media=[],
                primary_link=canonical_link(link),
                topic=CARD_TOPIC,
                dedupe_key=card_key(task.id, key),
            ),
            task_id=task.id,
            finding_key=key,
            mode=task.finding_mode,
            run_id=run_id,
            now=now,
            render_body=body,
        )
