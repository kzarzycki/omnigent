"""Question cards: post one, answer it once, and find the child a mirrored card belongs to."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import Request
from fastapi.responses import Response

from omnigent.db.utils import now_epoch
from omnigent.entities import Conversation
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.native.permission_modes import APPROVAL_SKIPPING_PERMISSION_MODES
from omnigent.policies.types import PolicyResult
from omnigent.runtime import pending_elicitations
from omnigent.runtime.policies.engine import PolicyEngine
from omnigent.runtime.question_card import ANSWER_LINE_PREFIX
from omnigent.server import (
    open_questions,
    owner_notify,
    question_answers,
    scheduled_task_proposals,
)
from omnigent.server.routes._sessions.common import session_stream
from omnigent.server.routes._sessions.helpers import (
    _ancestor_session_ids,
    _mcp_error_response,
    _mcp_tool_result,
    _publish_elicitation_request_to_ancestors,
    _publish_elicitation_resolved,
    _publish_elicitation_resolved_to_ancestors,
    _targeted_elicitation_event,
)
from omnigent.server.schemas import ElicitationRequestEvent, ElicitationRequestParams
from omnigent.stores import ConversationStore
from omnigent.stores.conversation_store import OpenQuestionLimitError
from omnigent.stores.permission_store import PermissionStore
from omnigent.tools.builtins.ask_user_question import SysAskUserQuestionTool

# Longest label for a question that has no ``header``.
_QUESTION_LABEL_CHARS = 80


def _question_choices(questions: list[Any], data: dict[str, Any]) -> dict[str, str]:
    """
    Map each question's short label to the choice the user gave.

    The label is the question's ``header`` when it has one, else its first 80
    characters, so a long card is never echoed back. A repeated label gets a
    ``" (2)"``-style suffix so every question keeps its own entry.

    :param questions: The published ``ask_user_question`` questions.
    :param data: The verdict: ``action`` plus, on accept, ``content`` keyed by
        question id, text or header, e.g. ``{"action": "accept", "content": {"Which?": "A"}}``.
    :returns: Labels to choices in question order, e.g. ``{"Release": "Yes"}``.
    """
    content = data.get("content") if data.get("action") == "accept" else None
    choices: dict[str, str] = {}
    for question in questions:
        if not isinstance(question, dict):
            question = {}
        text = question.get("question", "")
        header = question.get("header")
        label = header if isinstance(header, str) and header else text[:_QUESTION_LABEL_CHARS]
        if not isinstance(content, dict):
            choice = "(dismissed without an answer)"
        else:
            value = next(
                (
                    content[key]
                    for key in (question.get("id"), text, header)
                    if isinstance(key, str) and key in content
                ),
                None,
            )
            if isinstance(value, list):
                choice = ", ".join(str(item) for item in value) or "(no answer)"
            else:
                choice = str(value) if value not in (None, "") else "(no answer)"
        unique, copy = label, 1
        while unique in choices:
            copy += 1
            unique = f"{label} ({copy})"
        choices[unique] = choice
    return choices


def _question_answer_text(
    question_id: str,
    choices: dict[str, str],
    resolved_by: str | None = None,
    note: str | None = None,
) -> str:
    """
    Render a ``sys_ask_user_question`` verdict as the user message the session gets.

    :param question_id: The question's id, e.g. ``"question_0f3a..."``.
    :param choices: Label to choice per question, from :func:`_question_choices`.
    :param resolved_by: Ancestor session that resolved the card instead of the
        user, e.g. ``"conv_parent1"``; adds a line saying it is not the user's answer.
    :param note: That session's short note, added as its own line.
    :returns: One ``[answer to <id>] <label>: <choice>`` line per question.
    """
    prefix = f"{ANSWER_LINE_PREFIX}{question_id}] "
    lines = [f"{prefix}{label}: {choice}" for label, choice in choices.items()]
    if resolved_by:
        lines.insert(
            0, f"{prefix}Not your user's answer: session {resolved_by} resolved this card."
        )
        if note:
            lines.append(f"{prefix}Note from that session: {note}")
    return "\n".join(lines)


def _own_pending_question(question_id: str, session_id: str) -> dict[str, Any] | None:
    """
    Return the open ``sys_ask_user_question`` card *session_id* itself posted.

    Ancestors hold a mirror of a child's card under the same id, marked with the
    child's ``target_session_id``; a mirror is not the ancestor's own question.

    :param question_id: The question's id, e.g. ``"question_0f3a..."``.
    :param session_id: Session that may have asked, e.g. ``"conv_abc123"``.
    :returns: The card's event payload, or ``None`` when this session has no open card.
    """
    entry = pending_elicitations.lookup(question_id, conversation_id=session_id)
    if entry is None:
        return None
    target = (entry[1].get("params") or {}).get("target_session_id")
    return entry[1] if target in (None, session_id) else None


async def _post_question_card(
    question_id: str,
    session_id: str,
    ask_payload: dict[str, Any],
    conversation_store: ConversationStore,
) -> None:
    """
    Store and publish a question card whose answer nothing parks for.

    :param question_id: The card's new id, e.g. ``"question_0f3a..."``.
    :param session_id: Session that asks, e.g. ``"conv_abc123"``.
    :param ask_payload: The structured ``ask_user_question`` payload.
    :param conversation_store: The store that keeps the card.
    :raises OmnigentError: 400 when the session holds too many open questions.
    """
    event_payload = ElicitationRequestEvent(
        type="response.elicitation_request",
        elicitation_id=question_id,
        params=ElicitationRequestParams(
            mode="form",
            message="\n".join(question["question"] for question in ask_payload["questions"]),
            policy_name=SysAskUserQuestionTool.name(),
            ask_user_question=ask_payload,
        ),
        # Set here, not on publish: the card is stored first, and a restart restores it.
        created_at=now_epoch(),
    ).model_dump()
    ancestor_ids = await asyncio.to_thread(_ancestor_session_ids, conversation_store, session_id)
    try:
        await open_questions.store(
            conversation_store,
            session_id,
            question_id,
            event_payload,
            ancestor_ids=ancestor_ids,
            mirror=_targeted_elicitation_event(event_payload, target_session_id=session_id),
        )
    except OpenQuestionLimitError as exc:
        raise OmnigentError(
            f"{exc}; wait for an answer before asking more",
            code=ErrorCode.INVALID_INPUT,
        ) from exc
    session_stream.publish(session_id, event_payload)
    owner_notify.card_posted(session_id, question_id, ask_payload.get("ask"))
    await asyncio.to_thread(
        _publish_elicitation_request_to_ancestors,
        conversation_store,
        session_id,
        event_payload,
    )


# Questions whose answer is being posted, so a concurrent second verdict posts nothing.
# custom-lint: disable-next=workspace-scoped-cache -- ids are globally unique and short-lived
_answering_questions: set[str] = set()


async def _answer_question(
    session_id: str,
    question_id: str,
    data: dict[str, Any],
    conversation_store: ConversationStore | None,
    post_answer: Callable[[str], Awaitable[object]] | None,
    resolved_by: str | None = None,
    note: str | None = None,
    request: Request | None = None,
    user_id: str | None = None,
) -> None:
    """
    Deliver a ``sys_ask_user_question`` verdict as one user message, then clear its card.

    The answer is also recorded for ``sys_read_answer``, which is how the session
    tells it from a message another session typed with the same prefix.

    The answer is posted first, so a session that cannot take it keeps the card
    open for another try. Nothing is parked and no runner holds the question,
    so there is no Future to set and nothing to forward.

    :param session_id: Session that asked, e.g. ``"conv_abc123"``.
    :param question_id: The question's id, e.g. ``"question_0f3a..."``.
    :param data: The verdict payload.
    :param conversation_store: Store used to clear ancestor mirrors, or ``None``.
    :param post_answer: Posts text into the session as the answering user's message.
    :param resolved_by: Ancestor session resolving the card instead of the user,
        e.g. ``"conv_parent1"``; the answer is then recorded and worded as not the user's.
    :param note: That session's short note for the asking session.
    :param request: The answering user's request. A card that asks about scheduled-task
        changes applies them with it, before the answer is posted.
    :param user_id: That user.
    :raises OmnigentError: When this server cannot post the answer, or the user may not
        decide about the scheduled-task changes; the card then stays open.
    """
    card = _own_pending_question(question_id, session_id)
    if card is None and conversation_store is not None:
        # Asked before a server restart: the card is only in the store.
        await open_questions.restore_session(conversation_store, session_id)
        card = _own_pending_question(question_id, session_id)
    if card is None or question_id in _answering_questions:
        return
    if post_answer is None:
        raise OmnigentError(
            "This server cannot deliver question answers.", code=ErrorCode.INTERNAL_ERROR
        )
    ask = card.get("params", {}).get("ask_user_question") or {}
    choices = _question_choices(ask.get("questions") or [], data)
    _answering_questions.add(question_id)
    try:
        decided = await scheduled_task_proposals.decide(
            request,
            user_id,
            conversation_store,
            session_id=session_id,
            question_id=question_id,
            choices=choices,
            resolved_by=resolved_by,
            accepted=data.get("action") == "accept",
        )
        if decided is not None:
            choices = decided.choices
        text = _question_answer_text(question_id, choices, resolved_by, note)
        if asker := card["params"].get("reparented_from"):
            # The holder never saw the question; say what was asked and by whom.
            asked = " ".join(str(card["params"].get("message", "")).split())
            text = (
                f"{ANSWER_LINE_PREFIX}{question_id}] Asked by archived session {asker}: "
                f"{asked}\n{text}"
            )
        if decided is not None:
            text += f"\n{ANSWER_LINE_PREFIX}{question_id}] {json.dumps(decided.result)}"
        # Recorded first: the session may call sys_read_answer as soon as the message lands.
        await question_answers.save(
            conversation_store,
            question_id,
            question_answers.QuestionAnswer(
                session_id=session_id,
                action=str(data.get("action")),
                choices=choices,
                resolved_by=resolved_by,
                note=note if resolved_by else None,
            ),
        )
        try:
            await post_answer(text)
        except BaseException as exc:
            await question_answers.discard(conversation_store, question_id, session_id=session_id)
            if decided is not None and isinstance(exc, Exception):
                raise OmnigentError(
                    f"The scheduled-task changes are {decided.result['status']}, but the session "
                    f"could not be told: {exc} Answer the card again to retry.",
                    code=getattr(exc, "code", ErrorCode.INTERNAL_ERROR),
                ) from exc
            raise
        if conversation_store is not None:
            await open_questions.forget(
                conversation_store,
                session_id,
                question_id,
                ancestor_ids=await asyncio.to_thread(
                    _ancestor_session_ids, conversation_store, session_id
                ),
            )
        _publish_elicitation_resolved(
            session_id,
            question_id,
            action=data.get("action"),
            resolved_by=resolved_by,
            choices=choices if data.get("action") == "accept" else None,
        )
        if conversation_store is not None:
            await asyncio.to_thread(
                _publish_elicitation_resolved_to_ancestors,
                conversation_store,
                session_id,
                question_id,
                data.get("action"),
                resolved_by=resolved_by,
                choices=choices if data.get("action") == "accept" else None,
            )
    finally:
        _answering_questions.discard(question_id)


async def _is_resolvable_descendant(
    session_id: str,
    target_session_id: str,
    conversation_store: ConversationStore | None,
    user_id: str | None,
    permission_store: PermissionStore | None,
) -> bool:
    """
    Whether a mirrored card's target may receive a verdict sent to ``session_id``.

    The target is named inside the card, which a hook can write, so it counts only when
    it is a strict descendant of the session being resolved and, when users are
    tracked, owned by the resolving user.

    :param session_id: The session whose resolve URL was called, e.g. ``"conv_parent"``.
    :param target_session_id: The ``target_session_id`` the mirrored card names.
    :param conversation_store: Store used to walk the target's parents.
    :param user_id: The resolving user, or ``None`` in an unauthenticated server.
    :param permission_store: Store for the ownership check, or ``None`` to skip it.
    :returns: ``True`` only for an owned strict descendant.
    """
    if conversation_store is None:
        return False

    def _walk_to_ancestor() -> bool:
        seen: set[str] = set()
        current = conversation_store.get_conversation(target_session_id)
        while current is not None and current.id not in seen and len(seen) < 32:
            seen.add(current.id)
            parent = current.parent_conversation_id
            if parent is None:
                return False
            if parent == session_id:
                return True
            current = conversation_store.get_conversation(parent)
        return False

    if not await asyncio.to_thread(_walk_to_ancestor):
        return False
    if user_id is None or permission_store is None:
        return True
    from omnigent.server.session_orchestration import require_owned_session

    try:
        await asyncio.to_thread(
            require_owned_session, target_session_id, user_id, conversation_store, permission_store
        )
    except OmnigentError:
        return False
    return True


async def _propose_scheduled_task_changes(
    rpc_id: int | str | None,
    request: Request | None,
    conv: Conversation,
    tool_name: str,
    arguments: dict[str, Any],
    conversation_store: ConversationStore,
    engine: PolicyEngine,
    asked: PolicyResult | None,
    user_id: str | None,
) -> Response:
    """
    Answer a scheduled-task tool call with a proposal its user decides later.

    :param rpc_id: The JSON-RPC request id.
    :param request: The tool call's request.
    :param conv: The calling session.
    :param tool_name: The create, update or batch tool.
    :param arguments: The call's arguments, after any policy rewrote them.
    :param conversation_store: The store that keeps the proposal and its card.
    :param engine: The engine that evaluated the call.
    :param asked: The ASK this replaces, whose withheld writes land once the proposal is
        saved; ``None`` when the call was allowed.
    :param user_id: The call's authenticated user.
    :returns: The tool result; a refusal is an ``{"error": ...}`` result.
    """
    if request is None:
        return _mcp_error_response(rpc_id, -32000, "Proposing changes needs a request context")

    async def post_card(question_id: str, ask_payload: dict[str, Any]) -> None:
        await _post_question_card(question_id, conv.id, ask_payload, conversation_store)

    try:
        output = await scheduled_task_proposals.propose(
            request,
            conversation_store,
            conv,
            tool_name,
            arguments,
            user_id=user_id,
            skip_approval=engine.permission_mode in APPROVAL_SKIPPING_PERMISSION_MODES,
            post_card=post_card,
        )
    except OmnigentError as exc:
        return _mcp_tool_result(rpc_id, json.dumps({"error": f"{tool_name}: {exc}"}))
    if asked is not None:
        if asked.set_labels:
            await asyncio.to_thread(engine.apply_label_writes, asked.set_labels)
        if asked.state_updates:
            await asyncio.to_thread(engine.apply_state_updates, asked.state_updates)
    return _mcp_tool_result(rpc_id, json.dumps(output))
