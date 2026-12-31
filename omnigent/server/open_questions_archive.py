"""Ask metadata on question cards, and what happens to open cards on archive.

A card may carry ``ask`` metadata saying what it waits for. When its session is
archived, each open card the session itself asked is, in this order:

1. dismissed (``note="session_archived"``) when its ``blocked_ref`` is closed or
   merged, or names only that session (or the card proposes scheduled-task changes);
2. else moved to the nearest live ancestor session, or the repo's live coordinator;
3. else recorded on GitHub as a ``loop:hold`` label and a comment on
   ``blocked_ref`` (on a PR, on its linked issues too), then dismissed.
   A card with no ``blocked_ref`` has nowhere to be recorded: it is dismissed
   as session-local.

A card that can be neither moved nor recorded stays where it is.

The GitHub writes use the server's own token, so they happen only for sessions
owned by an admin or the local single user.
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from typing import Any

import httpx

from omnigent.entities.conversation import Conversation
from omnigent.runtime import session_stream
from omnigent.server import open_questions, question_answers
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.server.pr_watches import GitHubFetcher
from omnigent.stores.conversation_store import ConversationStore, OpenQuestionLimitError
from omnigent.stores.permission_store import PermissionStore
from omnigent.tools.builtins.ask_user_question import (
    ASK_KINDS,
    ASK_URGENCIES,
    QUESTION_ID_PREFIX,
    SysAskUserQuestionTool,
)
from omnigent.util.session_lifecycle import is_session_closed

_logger = logging.getLogger(__name__)

ARCHIVED_NOTE = "session_archived"
HOLD_LABEL = "loop:hold"
_SESSION_REF = "session"
_MAX_REF_CHARS = 200
_MAX_DONE_CHECK_CHARS = 500
_MAX_COMMENT_QUESTION_CHARS = 1000
_GITHUB_REF = re.compile(r"^([A-Za-z0-9-]+)/([A-Za-z0-9._-]+)#([0-9]+)$")
_LINKED_ISSUE = re.compile(
    r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?|part of):?\s+#([0-9]+)\b", re.IGNORECASE
)
_API = "https://api.github.com"

_permission_store: PermissionStore | None = None
_transport: httpx.AsyncBaseTransport | None = None


def configure(
    permission_store: PermissionStore | None,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> None:
    """
    Wire who may write to GitHub.

    :param permission_store: The server's permission store, or ``None`` without accounts.
    :param transport: Optional httpx transport for GitHub (used in tests).
    """
    global _permission_store, _transport
    _permission_store = permission_store
    _transport = transport


def parse_ask_metadata(raw: Any) -> dict[str, str] | None:
    """
    Validate the optional ``ask`` object of a question card.

    :param raw: The caller's value, e.g. ``{"kind": "approval", "blocked_ref": "o/r#1"}``.
    :returns: The metadata with ``urgency`` defaulted, or ``None`` when ``raw`` is ``None``.
        ``done_check`` is stored as text and never run by the server.
    :raises ValueError: On an unknown key or a value of the wrong type or length.
    """
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("ask must be an object")
    limits = {
        "kind": None,
        "blocked_ref": _MAX_REF_CHARS,
        "urgency": None,
        "done_check": _MAX_DONE_CHECK_CHARS,
    }
    ask: dict[str, str] = {}
    for key, value in raw.items():
        if key not in limits:
            raise ValueError(f"ask has an unknown key {key!r}")
        if value is None:
            continue
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"ask.{key} must be a non-empty string")
        limit = limits[key]
        if limit is not None and len(value) > limit:
            raise ValueError(f"ask.{key} must be at most {limit} characters")
        ask[key] = value.strip()
    for key, allowed in (("kind", ASK_KINDS), ("urgency", ASK_URGENCIES)):
        if key in ask and ask[key] not in allowed:
            raise ValueError(f"ask.{key} must be one of {', '.join(allowed)}")
    ask.setdefault("urgency", "normal")
    return ask


@dataclass(frozen=True)
class _Ref:
    owner: str
    repo: str
    number: int


def _github_ref(blocked_ref: str | None) -> _Ref | None:
    match = _GITHUB_REF.match(blocked_ref or "")
    if match is None or match[2] in (".", ".."):
        return None
    return _Ref(match[1], match[2], int(match[3]))


def _github_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url=_API,
        headers=GitHubFetcher()._headers("github.com"),
        transport=_transport,
        timeout=15.0,
    )


async def _read_issue(client: httpx.AsyncClient, ref: _Ref, number: int) -> dict[str, Any] | None:
    """Read an issue or PR; ``None`` when it cannot be read."""
    try:
        response = await client.get(f"/repos/{ref.owner}/{ref.repo}/issues/{number}")
        response.raise_for_status()
        body = response.json()
    except (httpx.HTTPError, ValueError):
        _logger.warning("Could not read %s/%s#%s", ref.owner, ref.repo, number, exc_info=True)
        return None
    return body if isinstance(body, dict) else None


def _hold_comment(session_id: str, event: dict[str, Any]) -> str:
    params = event.get("params") or {}
    lines = []
    for question in (params.get("ask_user_question") or {}).get("questions") or []:
        options = " / ".join(option["label"] for option in question["options"])
        lines.append(f"{question['question']} [{options}]")
    # Fenced, so the question's text can't mention anyone or link issues.
    text = "\n".join(lines)[:_MAX_COMMENT_QUESTION_CHARS].replace("```", "'''")
    return (
        f"Held: session `{session_id}` was archived with this question still open, "
        f"and no live session could take it.\n\n```text\n{text}\n```"
    )


async def _hold(client: httpx.AsyncClient, ref: _Ref, issue: dict[str, Any], comment: str) -> bool:
    """
    Label and comment the blocked issue or PR, and a PR's linked open issues.

    :returns: Whether every write succeeded.
    """
    numbers = [ref.number]
    if "pull_request" in issue:
        for found in _LINKED_ISSUE.findall(issue.get("body") or ""):
            number = int(found)
            if number in numbers:
                continue
            linked = await _read_issue(client, ref, number)
            if linked is None:
                return False
            if linked.get("state") == "open":
                numbers.append(number)
    base = f"/repos/{ref.owner}/{ref.repo}/issues"
    try:
        for number in numbers:
            response = await client.post(f"{base}/{number}/comments", json={"body": comment})
            response.raise_for_status()
            response = await client.post(f"{base}/{number}/labels", json={"labels": [HOLD_LABEL]})
            response.raise_for_status()
    except httpx.HTTPError:
        _logger.warning("Could not hold %s/%s#%s", ref.owner, ref.repo, ref.number, exc_info=True)
        return False
    return True


def _may_write_github(owner: str | None) -> bool:
    if _permission_store is None or owner == RESERVED_USER_LOCAL:
        return True
    return owner is not None and _permission_store.is_admin(owner)


def _is_live(conversation: Conversation | None) -> bool:
    return (
        conversation is not None
        and not conversation.archived
        and not is_session_closed(conversation.labels, conversation_id=conversation.id)
    )


def _coordinators(
    conversation_store: ConversationStore, owner: str | None, repo: str | None
) -> list[str]:
    """
    Live coordinator sessions of ``owner``: the repo's managers, then chiefs of staff.

    A coordinator is labelled ``omni.role=pm`` with the repo in ``omni.repos``, or
    ``omni.role=cos``. Newest activity first.
    """
    if _permission_store is not None and owner is None:
        return []
    managers: list[str] = []
    chiefs: list[str] = []
    after = None
    while True:
        page = conversation_store.list_conversations(
            limit=200,
            after=after,
            kind=None,
            owned_by=owner if _permission_store is not None else None,
            sort_by="updated_at",
            include_detail_blobs=False,
        )
        for conversation in page.data:
            if not _is_live(conversation):
                continue
            role = conversation.labels.get("omni.role")
            if role == "cos":
                chiefs.append(conversation.id)
            elif role == "pm" and repo:
                repos = re.split(r"[,\s]+", conversation.labels.get("omni.repos", "").lower())
                if repo.lower() in [name.rsplit("/", 1)[-1] for name in repos]:
                    managers.append(conversation.id)
        if not page.has_more or not page.data:
            return managers + chiefs
        after = page.last_id


async def _move(
    conversation_store: ConversationStore,
    session_id: str,
    target_id: str,
    question_id: str,
    event: dict[str, Any],
) -> bool:
    """
    Make ``target_id`` the session that holds and answers the card.

    The card is stored on the target before it leaves the source, so it always exists.

    :returns: ``False`` when the target cannot hold another card.
    """
    from omnigent.server.routes._sessions.helpers import (
        _ancestor_session_ids,
        _publish_elicitation_resolved,
        _targeted_elicitation_event,
    )

    params = dict(event.get("params") or {})
    params.pop("target_session_id", None)
    params.setdefault("reparented_from", session_id)
    moved = {**event, "params": params}
    old_ancestors = await asyncio.to_thread(_ancestor_session_ids, conversation_store, session_id)
    new_ancestors = await asyncio.to_thread(_ancestor_session_ids, conversation_store, target_id)
    try:
        await asyncio.to_thread(
            conversation_store.add_open_question, target_id, question_id, moved
        )
    except OpenQuestionLimitError:
        return False
    mirror = _targeted_elicitation_event(moved, target_session_id=target_id)
    for ancestor_id in new_ancestors:
        if ancestor_id != session_id:
            await asyncio.to_thread(
                conversation_store.add_open_question, ancestor_id, question_id, mirror
            )
    session_stream.publish(target_id, moved)
    for ancestor_id in new_ancestors:
        if ancestor_id != session_id:
            session_stream.publish(ancestor_id, mirror)
    keeps = {target_id, *new_ancestors} - {session_id}
    for holder_id in (session_id, *old_ancestors):
        if holder_id not in keeps:
            await asyncio.to_thread(
                conversation_store.remove_open_question, holder_id, question_id
            )
            _publish_elicitation_resolved(holder_id, question_id)
    return True


async def _dismiss(
    conversation_store: ConversationStore,
    session_id: str,
    question_id: str,
    event: dict[str, Any],
) -> None:
    """Close the card without posting into the archived session."""
    from omnigent.server.routes._sessions.helpers import (
        _ancestor_session_ids,
        _publish_elicitation_resolved,
        _publish_elicitation_resolved_to_ancestors,
    )
    from omnigent.server.routes._sessions.question_cards import _question_choices

    ask = (event.get("params") or {}).get("ask_user_question") or {}
    await question_answers.save(
        conversation_store,
        question_id,
        question_answers.QuestionAnswer(
            session_id=session_id,
            action="cancel",
            choices=_question_choices(ask.get("questions") or [], {"action": "cancel"}),
            resolved_by=session_id,
            note=ARCHIVED_NOTE,
        ),
    )
    ancestors = await asyncio.to_thread(_ancestor_session_ids, conversation_store, session_id)
    await open_questions.forget(
        conversation_store, session_id, question_id, ancestor_ids=ancestors
    )
    _publish_elicitation_resolved(session_id, question_id, action="cancel", resolved_by=session_id)
    await asyncio.to_thread(
        _publish_elicitation_resolved_to_ancestors,
        conversation_store,
        session_id,
        question_id,
        "cancel",
        resolved_by=session_id,
    )


async def _settle_card(
    conversation_store: ConversationStore,
    conversation: Conversation,
    question_id: str,
    event: dict[str, Any],
    client: httpx.AsyncClient,
) -> None:
    from omnigent.server.routes._sessions.helpers import _ancestor_session_ids
    from omnigent.server.routes._sessions.question_cards import _answering_questions

    if question_id in _answering_questions:
        return  # Its answer is being delivered right now.
    session_id = conversation.id
    ask = ((event.get("params") or {}).get("ask_user_question") or {}).get("ask") or {}
    blocked_ref = ask.get("blocked_ref")
    ref = _github_ref(blocked_ref)
    issue = await _read_issue(client, ref, ref.number) if ref else None
    proposal = await asyncio.to_thread(
        conversation_store.get_scheduled_task_proposal, session_id, question_id
    )
    if (
        proposal is not None
        or blocked_ref in (_SESSION_REF, session_id)
        or (issue is not None and issue.get("state") == "closed")
    ):
        await _dismiss(conversation_store, session_id, question_id, event)
        return

    owner = await asyncio.to_thread(conversation_store.get_session_owner, session_id)
    for ancestor_id in await asyncio.to_thread(
        _ancestor_session_ids, conversation_store, session_id
    ):
        ancestor = await asyncio.to_thread(conversation_store.get_conversation, ancestor_id)
        if _is_live(ancestor) and await _move(
            conversation_store, session_id, ancestor_id, question_id, event
        ):
            return
    repo = ref.repo if ref else None
    for target_id in await asyncio.to_thread(_coordinators, conversation_store, owner, repo):
        if target_id != session_id and await _move(
            conversation_store, session_id, target_id, question_id, event
        ):
            return

    if not blocked_ref:
        await _dismiss(conversation_store, session_id, question_id, event)
        return
    if (
        ref is not None
        and issue is not None
        and await asyncio.to_thread(_may_write_github, owner)
        and await _hold(client, ref, issue, _hold_comment(session_id, event))
    ):
        await _dismiss(conversation_store, session_id, question_id, event)
        return
    _logger.warning(
        "Question %s stays on archived session %s: no live session can take it and "
        "it could not be recorded on %s",
        question_id,
        session_id,
        blocked_ref,
        extra={"session_id": session_id},
    )


async def settle_archived_session(session_id: str, conversation_store: ConversationStore) -> None:
    """
    Dismiss, move or record every open question an archived session asked.

    Best-effort per card: a failure is logged and leaves that card in place.

    :param session_id: The archived session, e.g. ``"conv_abc123"``.
    :param conversation_store: The store that keeps the cards.
    """
    conversation = await asyncio.to_thread(conversation_store.get_conversation, session_id)
    if conversation is None or not conversation.archived:
        return
    cards = [
        (question_id, event)
        for question_id, event in conversation.open_questions.items()
        # Ancestors' copies of a child's card name the child; they are not ours.
        if question_id.startswith(QUESTION_ID_PREFIX)
        and (params := event.get("params") or {}).get("policy_name")
        == SysAskUserQuestionTool.name()
        and params.get("target_session_id") in (None, conversation.id)
    ]
    if not cards:
        return
    async with _github_client() as client:
        for question_id, event in cards:
            try:
                await _settle_card(conversation_store, conversation, question_id, event, client)
            except Exception:
                _logger.warning(
                    "Could not settle question %s of archived session %s",
                    question_id,
                    session_id,
                    exc_info=True,
                    extra={"session_id": session_id},
                )
