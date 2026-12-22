"""Scheduled-task changes an agent proposes and its session's owner decides later.

In a session that skips approval prompts nothing can hold a tool call open for the
owner, so an escalating create or update is saved on the session as a proposal, with a
question card for the owner's Inbox, and the call returns at once. A batch proposal
works the same way in every session. The changes are applied when the owner approves the
card, however much later and even after a server restart, by the code the Automations
page uses. An agent can post, withdraw and read a proposal, but never approve one: only
:func:`decide` applies it, given the owner's own request.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException, Request

from omnigent.entities import Conversation
from omnigent.entities.scheduled_task import ScheduledTask
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.policies.builtins._scheduled_task_diff import (
    FieldChange,
    TaskReview,
    is_non_escalating,
    render_proposal,
    scheduled_task_changes,
    scheduled_task_create_changes,
)
from omnigent.policies.builtins.safety import scheduled_task_review_error
from omnigent.runtime.policies.scheduled_task_snapshot import (
    load_owned_task_snapshot,
    session_owner,
    settings_digest,
    task_settings,
)
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.stores.conversation_store import ConversationStore
from omnigent.tools.builtins.ask_user_question import QUESTION_ID_PREFIX
from omnigent.tools.builtins.scheduled_tasks import (
    MAX_PROPOSED_CHANGES,
    SysScheduledTaskCreateTool,
    SysScheduledTaskProposeBatchTool,
    SysScheduledTaskUpdateTool,
)

if TYPE_CHECKING:
    from omnigent.server.routes.scheduled_tasks import ScheduledTaskChanges

_logger = logging.getLogger(__name__)

APPROVE = "Approve"
_DECLINE = "Decline"
# A longer card could not be read before approving it, and is stored on the session.
_MAX_CARD_CHARS = 60_000
_CHANGED = "it changed, or was deleted, after this was proposed"
_INTERRUPTED = (
    "the server stopped while applying this; check sys_scheduled_task_list before proposing it "
    "again"
)
PostCard = Callable[[str, dict[str, Any]], Awaitable[None]]


@dataclass(frozen=True)
class _Change:
    """One create (``task_id`` is ``None``) or update, compared with the stored task."""

    task_id: str | None
    name: str
    arguments: dict[str, Any]
    changes: list[FieldChange]
    before: dict[str, object] | None = field(default=None)

    @property
    def action(self) -> str:
        return "create" if self.task_id is None else "update"

    def as_json(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "scheduled_task_id": self.task_id,
            "name": self.name,
            "fields": [change.field for change in self.changes],
            "arguments": self.arguments,
            "expected": None if self.before is None else settings_digest(self.before),
        }


@dataclass(frozen=True)
class Decision:
    """A decided proposal: the choice as first recorded, and what became of the changes."""

    choices: dict[str, str]
    result: dict[str, Any]


def changes_service(request: Request | None) -> ScheduledTaskChanges | None:
    """The routes' checks and writes, or ``None`` on a server without scheduled tasks."""
    if request is None:
        return None
    return getattr(request.app.state, "scheduled_task_changes", None)


def _refuse(message: str, code: str = ErrorCode.INVALID_INPUT) -> OmnigentError:
    return OmnigentError(message, code=code)


def _tool_parameters(tool: SysScheduledTaskCreateTool | SysScheduledTaskUpdateTool) -> set[str]:
    return set(tool.get_schema()["function"]["parameters"]["properties"])


async def _compare(
    request: Request,
    service: ScheduledTaskChanges,
    raw: object,
    *,
    is_create: bool,
    conversation: Conversation,
    conversation_store: ConversationStore,
) -> _Change:
    """Check one change's arguments and compare it with the task it names.

    :raises OmnigentError: When no approval could make the change succeed, including when
        the session's owner does not own the task.
    """
    if not isinstance(raw, dict):
        raise _refuse("each change must be an object of tool arguments")
    arguments: dict[str, Any] = raw
    action = "create" if is_create else "update"
    error = scheduled_task_review_error(arguments, action=action)
    if error:
        raise _refuse(error)
    tool = SysScheduledTaskCreateTool() if is_create else SysScheduledTaskUpdateTool()
    unknown = sorted(set(arguments) - _tool_parameters(tool))
    if unknown:
        raise _refuse(f"{tool.name()} takes no {', '.join(map(repr, unknown))}")
    if "project_name" in arguments:
        if "project_id" in arguments:
            raise _refuse("set project_id or project_name, not both")
        if not isinstance(arguments["project_name"], str):
            raise _refuse("project_name must be a string; use project_id: null to clear")
    if is_create:
        await service.check(request, None, arguments)
        name = str(arguments["name"])
        return _Change(None, name, arguments, scheduled_task_create_changes(arguments))
    before = await asyncio.to_thread(
        load_owned_task_snapshot,
        arguments["scheduled_task_id"],
        conversation_id=conversation.id,
        root_conversation_id=conversation.root_conversation_id,
        conversation_store=conversation_store,
    )
    if before is None:
        raise _refuse(
            "scheduled_task_id must name one of your scheduled tasks, from "
            "sys_scheduled_task_list",
            ErrorCode.NOT_FOUND,
        )
    task_id = str(before["id"])
    await service.check(request, task_id, arguments)
    return _Change(
        task_id, str(before["name"]), arguments, scheduled_task_changes(arguments, before), before
    )


def _batch_items(arguments: Mapping[str, Any]) -> list[tuple[bool, object]]:
    """The batch tool's changes as ``(is_create, arguments)``, creates last."""
    extra = sorted(set(arguments) - {"updates", "creates"})
    if extra:
        raise _refuse(f"unknown arguments: {', '.join(map(repr, extra))}")
    items: list[tuple[bool, object]] = []
    for key, is_create in (("updates", False), ("creates", True)):
        given = arguments.get(key) or []
        if not isinstance(given, list):
            raise _refuse(f"{key} must be a list")
        items.extend((is_create, item) for item in given)
    if not 1 <= len(items) <= MAX_PROPOSED_CHANGES:
        raise _refuse(f"propose between 1 and {MAX_PROPOSED_CHANGES} changes")
    return items


async def propose(
    request: Request,
    conversation_store: ConversationStore,
    conversation: Conversation,
    tool_name: str,
    arguments: Mapping[str, Any],
    *,
    user_id: str | None,
    skip_approval: bool,
    post_card: PostCard,
) -> dict[str, Any]:
    """Save the changes a tool call asks for, and post the card that decides them.

    Changes that need no approval as a whole are applied at once instead.

    :param request: The agent's tool call, whose user owns the tasks.
    :param conversation: The session making the call.
    :param tool_name: The create, update or batch tool.
    :param arguments: The call's arguments, after any policy rewrote them.
    :param user_id: The call's user, or ``None`` without accounts.
    :param skip_approval: Whether the session skips approval prompts, so non-escalating
        updates don't ask.
    :param post_card: Publishes a question card for the session under the given id.
    :returns: The tool result, with ``status`` ``"pending_approval"`` or the outcome.
    :raises OmnigentError: When nothing was saved, naming the change at fault.
    """
    service = changes_service(request)
    if service is None:
        raise _refuse("this server does not support scheduled tasks")
    is_batch = tool_name == SysScheduledTaskProposeBatchTool.name()
    items = (
        _batch_items(arguments)
        if is_batch
        else [(tool_name == SysScheduledTaskCreateTool.name(), dict(arguments))]
    )
    compared: list[_Change] = []
    for position, (is_create, raw) in enumerate(items, start=1):
        try:
            change = await _compare(
                request,
                service,
                raw,
                is_create=is_create,
                conversation=conversation,
                conversation_store=conversation_store,
            )
        except OmnigentError as exc:
            if not is_batch:
                raise
            raise _refuse(f"change {position}: {exc}; nothing was proposed", exc.code) from exc
        if change.task_id is not None and any(c.task_id == change.task_id for c in compared):
            raise _refuse(f"change {position}: update each scheduled task once per proposal")
        compared.append(change)
    pending = [change for change in compared if change.changes]
    owner = await asyncio.to_thread(
        session_owner,
        conversation_store,
        conversation_id=conversation.id,
        root_conversation_id=conversation.root_conversation_id,
    )
    if owner is None and user_id not in (None, RESERVED_USER_LOCAL):
        raise _refuse("the session has no owner who could approve this", ErrorCode.FORBIDDEN)
    record: dict[str, Any] = {
        "proposal_id": f"proposal_{secrets.token_hex(16)}",
        "owner_user_id": owner,
        "status": "pending",
        "items": [change.as_json() for change in pending],
    }
    if not pending or (
        skip_approval
        and all(c.task_id is not None and is_non_escalating(c.changes) for c in pending)
    ):
        _logger.info(
            "applying %d non-escalating scheduled-task updates without asking",
            len(pending),
            extra={"session_id": conversation.id},
        )
        return await _apply(request, service, record)
    question = render_proposal([TaskReview(c.name, c.changes, c.before) for c in pending])
    if len(question) > _MAX_CARD_CHARS:
        raise _refuse("these changes are too long to review on one card; propose fewer at once")
    question_id = f"{QUESTION_ID_PREFIX}{secrets.token_hex(16)}"
    # Saved first, so the card can't be answered before there is a proposal to apply.
    if not await asyncio.to_thread(
        conversation_store.save_scheduled_task_proposal, conversation.id, question_id, record
    ):
        raise _refuse("the session no longer exists", ErrorCode.NOT_FOUND)
    try:
        await post_card(
            question_id,
            {
                "questions": [
                    {
                        "question": question,
                        "header": "Scheduled tasks",
                        "multiSelect": False,
                        "options": [
                            {"label": APPROVE, "description": "Apply every change shown."},
                            {"label": _DECLINE, "description": "Change nothing."},
                        ],
                    }
                ]
            },
        )
    except BaseException:
        await asyncio.to_thread(
            conversation_store.save_scheduled_task_proposal, conversation.id, question_id, None
        )
        raise
    return {
        "status": "pending_approval",
        "proposal_id": record["proposal_id"],
        "question_id": question_id,
        "message": (
            "Nothing has changed yet. Your user decides on a card in their Inbox, with no time "
            "limit; the server then applies the changes and tells you in a message that starts "
            f"with [answer to {question_id}]. Don't wait, poll or call this again; "
            "sys_read_answer confirms the outcome."
        ),
    }


def _result(record: Mapping[str, Any]) -> dict[str, Any]:
    """The part of a proposal the agent is told."""
    return {
        "proposal_id": record["proposal_id"],
        "status": record["status"],
        "items": [
            {key: value for key, value in item.items() if key not in ("arguments", "expected")}
            for item in record["items"]
        ],
    }


async def _apply(
    request: Request, service: ScheduledTaskChanges, record: Mapping[str, Any]
) -> dict[str, Any]:
    """Apply a proposal's changes in order, and return its result.

    Every task is checked before the first write, so a proposal reviewed against a task
    that has changed since writes nothing. A write that fails later stops the rest; the
    earlier ones stay, and each item says what happened to it.
    """
    items: list[dict[str, Any]] = [dict(item) for item in record["items"]]

    def finish(status: str) -> dict[str, Any]:
        for item in items:
            item.setdefault("status", "not_applied")
        return _result({**record, "status": status, "items": items})

    stale = await asyncio.to_thread(_changed_since_review, items, record["owner_user_id"])
    if stale:
        for item in stale:
            item.update(status="conflict", error=_CHANGED)
        return finish("conflict")
    for item in items:
        try:
            if item["action"] == "create":
                saved = await service.create(request, item["arguments"])
            else:
                saved = await service.update(
                    request,
                    item["scheduled_task_id"],
                    item["arguments"],
                    _review_guard(item["expected"]),
                )
        except Exception as exc:
            status = "failed"
            if isinstance(exc, OmnigentError):
                status = "conflict" if exc.code == ErrorCode.CONFLICT else status
                error = str(exc)
            elif isinstance(exc, HTTPException):
                error = str(exc.detail)
            else:
                _logger.exception("could not apply a proposed scheduled-task change")
                error = "internal server error"
            item.update(status=status, error=error)
            return finish(status)
        item.update(status="applied", scheduled_task_id=saved["id"], name=saved["name"])
    return finish("applied")


def _changed_since_review(items: list[dict[str, Any]], owner: str | None) -> list[dict[str, Any]]:
    """The updates whose task is gone, no longer the owner's, or has other settings now."""
    from omnigent.runtime import get_scheduled_task_store
    from omnigent.server.routes.scheduled_task_permissions import owns_scheduled_task

    store = get_scheduled_task_store()
    changed = []
    for item in items:
        if item["action"] == "create":
            continue
        task = None if store is None else store.get(item["scheduled_task_id"])
        if (
            task is None
            or not owns_scheduled_task(task, owner)
            or settings_digest(task_settings(task)) != item["expected"]
        ):
            changed.append(item)
    return changed


def _review_guard(expected: str) -> Callable[[ScheduledTask], None]:
    def guard(locked: ScheduledTask) -> None:
        if settings_digest(task_settings(locked)) != expected:
            raise OmnigentError(_CHANGED, code=ErrorCode.CONFLICT)

    return guard


def _require_owner(request: Request | None, user_id: str | None, owner: str | None) -> Request:
    """The request, if the proposal's owner sent it themselves.

    :raises OmnigentError: 403 for a session's request, or another person's.
    """
    from omnigent.server.routes.scheduled_task_permissions import request_from_agent

    decider = None if user_id == RESERVED_USER_LOCAL else user_id
    if request is None or request_from_agent(request) or decider != owner:
        raise OmnigentError(
            "Only the session's owner can decide about scheduled-task changes, on the card",
            code=ErrorCode.FORBIDDEN,
        )
    return request


async def decide(
    request: Request | None,
    user_id: str | None,
    conversation_store: ConversationStore | None,
    *,
    session_id: str,
    question_id: str,
    choices: dict[str, str],
    resolved_by: str | None,
    accepted: bool,
) -> Decision | None:
    """Carry out the answer to a proposal's card, once.

    A card answered again, because its first answer could not be delivered, returns the
    decision already made. Any answer but :data:`APPROVE` changes nothing.

    :param request: The answering user's request.
    :param user_id: That user.
    :param choices: The card's label to the choice given.
    :param resolved_by: The session that resolved the card instead of its user; it may
        withdraw the proposal, never approve it.
    :param accepted: Whether the card was answered rather than dismissed.
    :returns: The decision, or ``None`` when the card is an ordinary question.
    :raises OmnigentError: When whoever answers may not decide; the proposal stays open.
    """
    if conversation_store is None:
        return None
    record = await asyncio.to_thread(
        conversation_store.get_scheduled_task_proposal, session_id, question_id
    )
    if record is None:
        return None
    if resolved_by is not None:
        if accepted:
            raise _refuse("A session can dismiss a scheduled-task proposal but not answer it")
    else:
        request = _require_owner(request, user_id, record["owner_user_id"])
    if record["status"] != "pending":
        return Decision(record["choices"], record["result"])

    async def settle(result: dict[str, Any], *, was: str) -> bool:
        # The arguments are dropped: nothing applies them again.
        settled = {
            "proposal_id": record["proposal_id"],
            "owner_user_id": record["owner_user_id"],
            "status": result["status"],
            "choices": choices,
            "result": result,
        }
        return await asyncio.to_thread(
            conversation_store.save_scheduled_task_proposal,
            session_id,
            question_id,
            settled,
            expected_status=was,
        )

    approved = resolved_by is None and accepted and list(choices.values()) == [APPROVE]
    if approved:
        # Claimed as failed before the first write: a crash halfway must not leave a
        # proposal that a second approval would apply twice.
        result = {**_result({**record, "status": "failed"}), "error": _INTERRUPTED}
    else:
        result = _result({**record, "status": "declined"})
    if not await settle(result, was="pending"):
        settled = await asyncio.to_thread(
            conversation_store.get_scheduled_task_proposal, session_id, question_id
        )
        if settled is None:
            raise _refuse("the proposal no longer exists", ErrorCode.NOT_FOUND)
        return Decision(settled["choices"], settled["result"])
    if approved:
        service = changes_service(request)
        assert request is not None
        if service is None:
            result = {**result, "error": "this server does not support scheduled tasks"}
        else:
            result = await _apply(request, service, record)
        await settle(result, was="failed")
    return Decision(choices, result)


async def read_result(
    conversation_store: ConversationStore, *, session_id: str, question_id: str
) -> dict[str, Any] | None:
    """What became of the proposal behind a card, or ``None`` for an ordinary question."""
    record = await asyncio.to_thread(
        conversation_store.get_scheduled_task_proposal, session_id, question_id
    )
    if record is None:
        return None
    return record.get("result") or _result(record)
