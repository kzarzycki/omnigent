"""When a session is worth a push notice: a plain state machine with no I/O.

A turn end is due once the session has stayed idle for a while. Each phone is told once
until the owner opens the session or writes to it. A question is told at once.
"""

from __future__ import annotations

from collections.abc import Callable, Hashable
from dataclasses import dataclass
from enum import StrEnum

from cachetools import LRUCache

SETTLE_S = 10.0
# Sessions and questions remembered as told; the oldest are forgotten first.
_REMEMBERED = 4096


class NoticeKind(StrEnum):
    """What a notice says."""

    FINISHED = "finished"
    FAILED = "failed"
    QUESTION = "question"


@dataclass
class _TurnEnd:
    failed: bool
    # When to tell; ``None`` while a child session still runs.
    due: float | None
    # Background work ended, not a turn: only phones that held out for it are left to tell.
    after_background_work: bool = False


@dataclass(frozen=True)
class DueTurnEnd[Key: Hashable]:
    """A turn end that has settled."""

    session: Key
    kind: NoticeKind


class PushDecisions[Key: Hashable]:
    """Turns session events into notices; every method is called from one thread."""

    def __init__(
        self,
        *,
        clock: Callable[[], float],
        is_running: Callable[[Key], bool],
        has_running_child: Callable[[Key], bool],
        has_open_question: Callable[[Key], bool],
    ) -> None:
        self._clock = clock
        self._is_running = is_running
        self._has_running_child = has_running_child
        self._has_open_question = has_open_question
        self._waiting: dict[Key, _TurnEnd] = {}
        self._held_for_work: LRUCache[Key, bool] = LRUCache(_REMEMBERED)
        # The phones told about each session since its owner last opened it.
        self._told: LRUCache[Key, set[str]] = LRUCache(_REMEMBERED)
        self._questions: LRUCache[tuple[Key, str], bool] = LRUCache(_REMEMBERED)

    def turn_started(self, session: Key) -> None:
        """The session works again, so its last turn end was only a step."""
        self._waiting.pop(session, None)
        self._held_for_work.pop(session, None)

    def turn_ended(self, session: Key, *, failed: bool) -> None:
        """A running turn finished or stopped with an error."""
        self._waiting[session] = _TurnEnd(failed, self._clock() + SETTLE_S)

    def turn_failed_late(self, session: Key) -> None:
        """An error arrived for a turn that had already gone idle."""
        if waiting := self._waiting.get(session):
            waiting.failed = True

    def turn_dropped(self, session: Key) -> None:
        """The turn was stopped, or lost with its machine: nothing to tell."""
        self.turn_started(session)

    def child_ended(self, parent: Key) -> None:
        """A child stopped running; the last one starts its idle parent's wait."""
        if self._is_running(parent) or self._has_running_child(parent):
            return
        if waiting := self._waiting.get(parent):
            waiting.due = self._clock() + SETTLE_S
        else:
            self.turn_ended(parent, failed=False)

    def question_asked(self, session: Key, question_id: str) -> bool:
        """Whether to tell this question now; a question is told once."""
        self._waiting.pop(session, None)
        self._held_for_work.pop(session, None)
        key = (session, question_id)
        if key in self._questions:
            return False
        self._questions[key] = True
        return True

    def session_opened(self, session: Key) -> None:
        """The owner opened the session or wrote to it."""
        self._told.pop(session, None)
        self.stop_holding(session)

    def claim(self, session: Key, phone: str) -> bool:
        """Whether *phone* is still to be told of a turn end; claiming counts as telling it."""
        told = self._told.setdefault(session, set())
        if phone in told:
            return False
        told.add(phone)
        return True

    def hold_for_background_work(self, session: Key) -> None:
        """Some phones wait for the session's background work to end."""
        self._held_for_work[session] = True

    def stop_holding(self, session: Key) -> None:
        """No phone waits for background work any more."""
        self._held_for_work.pop(session, None)
        waiting = self._waiting.get(session)
        if waiting is not None and waiting.after_background_work:
            del self._waiting[session]

    def background_work_ended(self, session: Key) -> None:
        """Start the wait for the phones that held out for it."""
        if self._held_for_work.pop(session, None) and session not in self._waiting:
            self._waiting[session] = _TurnEnd(
                False, self._clock() + SETTLE_S, after_background_work=True
            )

    def next_due(self) -> float | None:
        """When to call :meth:`take_due` next."""
        return min(
            (end.due for end in self._waiting.values() if end.due is not None), default=None
        )

    def take_due(self) -> list[DueTurnEnd[Key]]:
        """The turn ends that have settled by now, each handed out once."""
        now = self._clock()
        settled: list[DueTurnEnd[Key]] = []
        for session, end in list(self._waiting.items()):
            if end.due is None or end.due > now:
                continue
            if self._has_running_child(session):
                end.due = None
                continue
            del self._waiting[session]
            # The open question was told already, and says more.
            if self._has_open_question(session):
                continue
            kind = NoticeKind.FAILED if end.failed else NoticeKind.FINISHED
            settled.append(DueTurnEnd(session, kind))
        return settled
