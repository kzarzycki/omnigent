"""Answers to ``sys_ask_user_question`` cards, kept for the asking session to read back.

The answer also reaches the session as a user message, but any session that can
message it can type the same ``[answer to <id>]`` text. Only the server records an
entry here, when the session's user answers the card, so ``sys_read_answer`` is the
proof that an answer came through the card. An ancestor session's resolution is
recorded too, marked with ``resolved_by`` so it never reads as the user's answer.

Each answer is also stored on the asking session, so it reads back after a restart.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections import OrderedDict
from dataclasses import asdict, dataclass

from omnigent.stores.conversation_store import ConversationStore

_logger = logging.getLogger(__name__)

# Enough for every open question on a busy server; the oldest answer goes first.
_MAX_ANSWERS = 2048


@dataclass(frozen=True)
class QuestionAnswer:
    """
    One card answer as the server delivered it.

    :param session_id: The session that asked, e.g. ``"conv_abc123"``.
    :param action: The card verdict: ``"accept"``, ``"decline"`` or ``"cancel"``.
    :param choices: Question label to the choice. The label is the question's header,
        else its first 80 characters, never the full text, e.g. ``{"Release": "Yes"}``.
    :param resolved_by: The ancestor session that resolved the card instead of its user,
        e.g. ``"conv_parent1"``; ``None`` when the card's own user answered.
    :param note: The resolving session's short note, only with ``resolved_by``.
    """

    session_id: str
    action: str
    choices: dict[str, str]
    resolved_by: str | None = None
    note: str | None = None


# custom-lint: disable-next=workspace-scoped-cache -- ids are unique, lookups session-checked
_answers: OrderedDict[str, QuestionAnswer] = OrderedDict()
_lock = threading.Lock()


def record(question_id: str, answer: QuestionAnswer) -> None:
    """Remember *answer* for *question_id*, dropping the oldest past the cap."""
    with _lock:
        _answers[question_id] = answer
        _answers.move_to_end(question_id)
        while len(_answers) > _MAX_ANSWERS:
            _answers.popitem(last=False)


def forget(question_id: str) -> None:
    """Drop the answer for *question_id*, e.g. when its delivery failed."""
    with _lock:
        _answers.pop(question_id, None)


def lookup(question_id: str, *, session_id: str) -> QuestionAnswer | None:
    """Return the answer to *question_id* when *session_id* asked it, else ``None``."""
    with _lock:
        answer = _answers.get(question_id)
    if answer is None or answer.session_id != session_id:
        return None
    return answer


async def save(
    conversation_store: ConversationStore | None, question_id: str, answer: QuestionAnswer
) -> None:
    """
    Record *answer* here and on the asking session; a failed store write is only logged.

    :param conversation_store: The store that keeps the answer, or ``None``.
    :param question_id: The card's id, e.g. ``"question_0f3a..."``.
    :param answer: The answer about to be delivered.
    """
    record(question_id, answer)
    if conversation_store is None:
        return
    fields = asdict(answer)
    session_id = fields.pop("session_id")
    try:
        await asyncio.to_thread(
            conversation_store.add_question_answer, session_id, question_id, fields
        )
    except Exception:
        _logger.warning("Could not store the answer to %s", question_id, exc_info=True)


async def discard(
    conversation_store: ConversationStore | None, question_id: str, *, session_id: str
) -> None:
    """
    Drop an answer that was not delivered; a failed store write is only logged.

    :param conversation_store: The store that keeps the answer, or ``None``.
    :param question_id: The card's id, e.g. ``"question_0f3a..."``.
    :param session_id: Session that asked, e.g. ``"conv_abc123"``.
    """
    forget(question_id)
    if conversation_store is None:
        return
    try:
        await asyncio.to_thread(conversation_store.remove_question_answer, session_id, question_id)
    except Exception:
        _logger.warning("Could not remove the answer to %s", question_id, exc_info=True)


async def read(
    conversation_store: ConversationStore, question_id: str, *, session_id: str
) -> QuestionAnswer | None:
    """
    Return the answer from memory, else the one stored before a restart.

    :param conversation_store: The store that keeps the answer.
    :param question_id: The card's id, e.g. ``"question_0f3a..."``.
    :param session_id: Session that asked, e.g. ``"conv_abc123"``.
    :returns: The answer, or ``None`` when this session has none.
    """
    answer = lookup(question_id, session_id=session_id)
    if answer is not None:
        return answer
    fields = await asyncio.to_thread(
        conversation_store.get_question_answer, session_id, question_id
    )
    return None if fields is None else QuestionAnswer(session_id=session_id, **fields)


def reset_for_tests() -> None:
    """Clear every recorded answer."""
    with _lock:
        _answers.clear()
