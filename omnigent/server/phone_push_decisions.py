"""When a session is worth a notice: a plain state machine with no I/O.

A turn end is due once the session has stayed idle for a while, and is told once until
its owner opens the session or writes to it. A question is told at once. A notice for the
session on the phone's screen waits until the owner has seen it there or has left.
"""

from __future__ import annotations

from collections.abc import Callable, Hashable
from dataclasses import dataclass
from enum import StrEnum

from cachetools import LRUCache

SETTLE_S = 10.0
# The phone names its session every 10 seconds; one missed time doesn't count as leaving.
ON_SCREEN_S = 20.0
# By now an open page shows what happened, so naming the session again means it was seen.
SEEN_AFTER_S = 5.0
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
    # Background work ended, not a turn: void once nobody waits for that.
    after_background_work: bool = False
    # Due, and waiting only for the owner to see it on the phone or leave.
    on_screen: bool = False


@dataclass(frozen=True)
class DueNotice[Key: Hashable]:
    """A notice whose time has come."""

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
        # When the newest question arrived in a session that was on the phone's screen.
        self._waiting_questions: dict[Key, float] = {}
        # Sessions on a phone's screen, and until when that counts.
        self._on_screen: dict[Key, float] = {}
        self._held_for_work: LRUCache[Key, bool] = LRUCache(_REMEMBERED)
        self._told: LRUCache[Key, bool] = LRUCache(_REMEMBERED)
        self._questions: LRUCache[tuple[Key, str], bool] = LRUCache(_REMEMBERED)
        # Sessions whose notice may still be on the phone.
        self._shown: LRUCache[Key, bool] = LRUCache(_REMEMBERED)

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
            waiting.on_screen = False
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
        if self._screen_until(session) is None:
            return True
        self._waiting_questions[session] = self._clock()
        return False

    def session_opened(self, session: Key) -> bool:
        """The owner opened the session or wrote to it; whether its notice should go."""
        self._told.pop(session, None)
        self.stop_holding(session)
        return self._shown.pop(session, False)

    def on_screen(self, session: Key) -> bool:
        """
        A phone says the session is on its screen.

        :returns: Whether the owner saw a finished turn there, so it needs no notice.
        """
        now = self._clock()
        self._on_screen = {key: until for key, until in self._on_screen.items() if until > now}
        self._on_screen[session] = now + ON_SCREEN_S
        asked = self._waiting_questions.get(session)
        if asked is not None and now - asked >= SEEN_AFTER_S:
            del self._waiting_questions[session]
        waiting = self._waiting.get(session)
        if waiting is None or not waiting.on_screen:
            return False
        del self._waiting[session]
        return not waiting.failed

    def left_screen(self, session: Key) -> None:
        """The session is no longer on the phone's screen, so what waits for that is due."""
        self._on_screen.pop(session, None)
        waiting = self._waiting.get(session)
        if waiting is not None and waiting.on_screen:
            waiting.due = self._clock()

    def claim(self, session: Key) -> bool:
        """Whether a turn end is still to be told; claiming counts as telling it."""
        if session in self._told:
            return False
        self._told[session] = True
        return True

    def sending(self, session: Key) -> None:
        """A notice for the session is on its way to the phone."""
        self._shown[session] = True

    def not_sent(self, session: Key) -> None:
        """Its notice was dropped, so the next turn end is told."""
        self._told.pop(session, None)

    def hold_for_background_work(self, session: Key) -> None:
        """The owner wants to hear once the session's background work ends."""
        self._held_for_work[session] = True

    def stop_holding(self, session: Key) -> None:
        """Nobody waits for the session's background work any more."""
        self._held_for_work.pop(session, None)
        waiting = self._waiting.get(session)
        if waiting is not None and waiting.after_background_work:
            del self._waiting[session]

    def background_work_ended(self, session: Key) -> None:
        """Start the wait for an owner who held out for it."""
        if self._held_for_work.pop(session, None) and session not in self._waiting:
            self._waiting[session] = _TurnEnd(
                False, self._clock() + SETTLE_S, after_background_work=True
            )

    def next_due(self) -> float | None:
        """When to call :meth:`take_due` next."""
        now = self._clock()
        dues = [end.due for end in self._waiting.values() if end.due is not None]
        dues += [self._on_screen.get(session, now) for session in self._waiting_questions]
        return min(dues, default=None)

    def take_due(self) -> list[DueNotice[Key]]:
        """The notices due by now, each handed out once."""
        now = self._clock()
        due: list[DueNotice[Key]] = []
        for session, end in list(self._waiting.items()):
            if end.due is None or end.due > now:
                continue
            if self._has_running_child(session):
                end.due = None
                continue
            until = self._screen_until(session)
            if until is not None:
                end.due, end.on_screen = until, True
                continue
            del self._waiting[session]
            # The open question was told already, and says more.
            if self._has_open_question(session):
                continue
            kind = NoticeKind.FAILED if end.failed else NoticeKind.FINISHED
            due.append(DueNotice(session, kind))
        for session in list(self._waiting_questions):
            if self._screen_until(session) is None:
                del self._waiting_questions[session]
                if self._has_open_question(session):
                    due.append(DueNotice(session, NoticeKind.QUESTION))
        return due

    def _screen_until(self, session: Key) -> float | None:
        until = self._on_screen.get(session)
        return until if until is not None and until > self._clock() else None
