"""Elicitation routes: resolve and get elicitations."""

from __future__ import annotations

import asyncio
import json
import secrets
from typing import Annotated, Any

from fastapi import (
    APIRouter,
    Body,
    HTTPException,
    Request,
)
from pydantic import BaseModel, ConfigDict, Field
from starlette.responses import JSONResponse

from omnigent.db.utils import shared_read_scope
from omnigent.debug_logging import add_audit_attrs
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.runner.routing import RunnerRouter
from omnigent.runtime import (
    pending_elicitations,
)
from omnigent.runtime.policies.approval import _ELICITATION_MODE
from omnigent.server import open_questions, question_answers, scheduled_task_proposals
from omnigent.server._elicitation_registry import (
    _harness_elicitation_owners,
    _harness_elicitation_registry,
    _harness_parked_elicitations,
    _harness_pre_resolved_elicitations,
    _ParkedHarnessElicitation,
    _PreResolvedHarnessElicitation,
)
from omnigent.server.auth import (
    LEVEL_EDIT,
    LEVEL_READ,
    AuthProvider,
)
from omnigent.server.open_questions_archive import parse_ask_metadata
from omnigent.server.permissions import filter_accessible_sessions
from omnigent.server.preference_requests import read_preference_payload
from omnigent.server.routes._auth_helpers import (
    attribution_user as _attribution_user,
)
from omnigent.server.routes._auth_helpers import (
    get_user_id as _get_user_id,
)
from omnigent.server.routes._auth_helpers import (
    require_access_and_level as _require_access_and_level,
)
from omnigent.server.routes._auth_helpers import (
    require_user as _require_user,
)
from omnigent.server.routes._errors import session_not_found as _session_not_found
from omnigent.server.routes._sessions.common import (
    _logger,
    get_server_runner_router,
    session_stream,
    set_server_runner_router,
)
from omnigent.server.routes._sessions.helpers import (
    _ancestor_session_ids,
    _apply_pending_policy_ask_writes,
    _pending_elicitation_snapshots,
    _structured_ask_user_question,
)
from omnigent.server.routes._sessions.orchestration import (
    _resolve_elicitation,
)
from omnigent.server.routes._sessions.question_cards import (
    _answer_question,
    _own_pending_question,
    _post_question_card,
)
from omnigent.server.schemas import (
    ElicitationRequestEvent,
    ElicitationRequestParams,
    ElicitationResult,
)
from omnigent.server.session_live_state import settle_pending_count_writes
from omnigent.server.session_orchestration import (
    require_owned_session,
    require_private_orchestration,
)
from omnigent.stores import AgentStore, ConversationStore
from omnigent.stores.permission_store import PermissionStore
from omnigent.tools.builtins.ask_user_question import QUESTION_ID_PREFIX, SysAskUserQuestionTool
from omnigent.util.uuid import normalize_uuid

# Level needed to view or answer an elicitation. Elicitations carry
# collaborative prompts (``AskUserQuestion``, plan review, MCP forms) as
# well as policy ASK gates, and the in-band ``approval`` session event
# resolves the same elicitations at the events route's edit bar — so the
# two paths must stay at the same level. Raising it to owner is a product
# decision that needs a "waiting for the owner" UI state first.
ELICITATION_RESOLVE_LEVEL: int = LEVEL_EDIT
CHILD_QUESTION_ANSWER_MAX_BYTES = 32 * 1024

# Sessions one batch read of open prompts may name: a full session-list page.
MAX_PENDING_ELICITATION_SESSIONS = 1000

# Longest note an ancestor session may leave with a resolved question.
MAX_RESOLVE_NOTE_CHARS = 500


class _ElicitationResolveRequest(ElicitationResult):
    """Route payload for URL-based or orchestrated cross-session elicitation resolution."""

    session_id: str | None = None


class _PendingElicitationsRequest(BaseModel):
    """Sessions whose open prompts are wanted."""

    model_config = ConfigDict(extra="forbid")

    session_ids: list[str] = Field(max_length=MAX_PENDING_ELICITATION_SESSIONS)


def _normalize_answer_keys(
    answers: dict[str, Any], questions: list[dict[str, Any]]
) -> dict[str, Any]:
    """
    Rewrite a resolver's ``answers`` keys to ones that name a question on the card.

    An exact id, header or text key is kept. Otherwise one pair of matching outer
    quotes is stripped (some harnesses deliver ``'"Merge it"'`` for ``'Merge it'``),
    and ``q<n>`` or ``<n>`` names the question at 0-based position ``n``.

    :param answers: Key to chosen label(s), e.g. ``{"q0": "Yes"}``.
    :param questions: The card's published questions.
    :returns: The same values under matching keys.
    :raises OmnigentError: 400 when a key matches no question, or a rewritten key
        names a question another key already answers.
    """
    owners: dict[str, set[int]] = {}
    for index, question in enumerate(questions):
        for field in ("id", "header", "question"):
            if question.get(field):
                owners.setdefault(question[field], set()).add(index)
    indexes = {
        alias: index for index in range(len(questions)) for alias in (str(index), f"q{index}")
    }

    normalized: dict[str, Any] = {}
    rewritten: list[tuple[str, str]] = []
    unknown: list[str] = []
    for key, value in answers.items():
        name = key
        if name not in owners and len(name) > 1 and name[0] == name[-1] and name[0] in "\"'":
            name = name[1:-1]
        if name not in owners and name in indexes:
            question = questions[indexes[name]]
            name = question.get("id") or question["question"]
        if name not in owners:
            unknown.append(key)
            continue
        if name != key:
            rewritten.append((key, name))
        normalized[name] = value
    # An unmatched key would close the card with "(no answer)", which cannot be undone.
    if unknown:
        raise OmnigentError(
            f"answers keys {unknown} match no question; use one of {list(owners)}",
            code=ErrorCode.INVALID_INPUT,
        )
    # Two keys for one question would silently drop one of the answers.
    for key, name in rewritten:
        others = (other for other in normalized if other != name)
        if name in answers or any(owners[other] & owners[name] for other in others):
            raise OmnigentError(
                f"answers key {key!r} names a question another key already answers",
                code=ErrorCode.INVALID_INPUT,
            )
    if len({name for _, name in rewritten}) < len(rewritten):
        raise OmnigentError(
            "several answers keys name the same question", code=ErrorCode.INVALID_INPUT
        )
    return normalized


def register_elicitations_routes(
    router: APIRouter,
    *,
    conversation_store: ConversationStore,
    agent_store: AgentStore,
    runner_router: RunnerRouter | None = None,
    auth_provider: AuthProvider | None = None,
    permission_store: PermissionStore | None = None,
) -> None:
    """Register the elicitations routes on router."""

    @router.post(
        "/sessions/{session_id}/elicitations/{elicitation_id}/resolve",
        # Internal elicitation flow — hidden from the public API reference.
        include_in_schema=False,
        status_code=202,
        # response_model=None: the body is a small acknowledgement
        # dict, not a domain model.
        response_model=None,
    )
    async def resolve_elicitation(
        request: Request,
        session_id: str,
        elicitation_id: str,
        body: _ElicitationResolveRequest,
    ) -> dict[str, bool] | JSONResponse:
        """
        Resolve an outstanding elicitation by its URL (URL-based elicitation)
        or on another owned session via orchestrated ``sys_session_resolve_elicitation``.

        The dedicated, RESTful counterpart to delivering a verdict
        via the ``type == "approval"`` event on
        ``POST /v1/sessions/{id}/events``. An elicitation request
        published in ``mode == "url"`` carries this endpoint's path
        as its ``params.url``; the client hits it directly with the
        MCP :class:`ElicitationResult` body instead of POSTing a
        generic approval event. When ``body.session_id`` or
        ``ORCHESTRATION_SOURCE_HEADER`` is present, ``session_id`` in the
        URL is the resolving session (``resolver_id``) and ``body.session_id``
        is the target session; self-resolution and ``question_*`` cards are
        strictly refused and ``require_private_orchestration`` is enforced.

        :param request: The inbound request, used for identity
            extraction.
        :param session_id: Session/conversation identifier (or ``resolver_id``
            for orchestrated cross-session resolution), e.g. ``"conv_abc123"``.
        :param elicitation_id: Correlation id of the elicitation to
            resolve, e.g. ``"elicit_abc123"``. Taken from the URL
            path, not the body.
        :param body: The MCP-shaped verdict — ``action``
            (``"accept"`` / ``"decline"`` / ``"cancel"``), optional form
            ``content``, and optional ``session_id`` for cross-session
            orchestration.
        :returns: ``{"queued": False}`` — resolution is synchronous
            and persists no conversation item.
        :raises OmnigentError: 404 if no session exists; 400/403 on
            refused orchestrated resolution.
        """
        user_id = _get_user_id(request, auth_provider)
        verdict_fields = body.model_dump(exclude={"session_id"}, exclude_none=True)
        post_message = getattr(request.app.state, "post_server_message", None)
        if body.session_id is not None or ORCHESTRATION_SOURCE_HEADER in request.headers:
            resolver_id = session_id
            target_session_id = body.session_id
            if not isinstance(target_session_id, str) or not target_session_id.strip():
                raise OmnigentError(
                    "session_id is required for orchestrated elicitation resolution",
                    code=ErrorCode.INVALID_INPUT,
                )
            if elicitation_id.startswith(QUESTION_ID_PREFIX):
                raise OmnigentError(
                    "Use sys_resolve_question to resolve question cards",
                    code=ErrorCode.INVALID_INPUT,
                )
            normalized_resolver = normalize_uuid(resolver_id) or resolver_id
            normalized_target = normalize_uuid(target_session_id) or target_session_id
            if normalized_target == normalized_resolver:
                raise OmnigentError(
                    "A session cannot resolve its own elicitation",
                    code=ErrorCode.INVALID_INPUT,
                )
            source = await asyncio.to_thread(
                require_private_orchestration,
                request,
                user_id,
                conversation_store,
                permission_store,
                target_id=target_session_id,
            )
            if source.id != normalized_resolver:
                raise OmnigentError(
                    "Orchestration source header must match the resolving session",
                    code=ErrorCode.FORBIDDEN,
                )
            target_conv = await asyncio.to_thread(
                conversation_store.get_conversation, normalized_target
            )
            if target_conv is None:
                raise _session_not_found()
            add_audit_attrs(
                resolved_by=source.id,
                target_session_id=target_conv.id,
                elicitation_id=elicitation_id,
                action=body.action,
            )
            _resolve_data = {"elicitation_id": elicitation_id, **verdict_fields}
            resolution = await _resolve_elicitation(
                target_conv.id,
                _resolve_data,
                runner_router,
                conversation_store,
                post_answer=(
                    (lambda text: post_message(target_conv.id, user_id, text))
                    if post_message is not None
                    else None
                ),
            )
            if resolution in ("stale", "expired"):
                return {"queued": False}
            await _apply_pending_policy_ask_writes(
                target_conv.id, target_conv, conversation_store, agent_store, _resolve_data
            )
            return {"queued": False}

        access = await _require_access_and_level(
            user_id, session_id, ELICITATION_RESOLVE_LEVEL, permission_store, conversation_store
        )
        conv = access.conversation
        if conv is None:
            conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
            if conv is None:
                raise _session_not_found()
        _resolve_data = {"elicitation_id": elicitation_id, **verdict_fields}
        # Wired by the app; absent, a question answer refuses and keeps its card.
        resolution = await _resolve_elicitation(
            session_id,
            _resolve_data,
            runner_router,
            conversation_store,
            post_answer=(
                (lambda text: post_message(session_id, user_id, text))
                if post_message is not None
                else None
            ),
            user_id=user_id,
            permission_store=permission_store,
            request=request,
            resolved_by=_attribution_user(user_id),
        )
        if resolution == "in_flight":
            return {"queued": False, "already_answered": True}
        if resolution in ("stale", "expired"):
            return {"queued": False}
        await settle_pending_count_writes()
        # Apply any policy writes deferred by the relay tool-call ASK gate
        # (e.g. a cost-budget checkpoint) now that the verdict is in.
        await _apply_pending_policy_ask_writes(
            session_id, conv, conversation_store, agent_store, _resolve_data
        )
        return {"queued": False}

    @router.post(
        "/sessions/{session_id}/questions",
        # Runner-side tool endpoint — hidden from the public API reference.
        include_in_schema=False,
        response_model=None,
    )
    async def ask_question(
        request: Request,
        session_id: str,
        body: dict[str, Any],
    ) -> dict[str, str]:
        """
        Publish a ``sys_ask_user_question`` card and return its id without waiting.

        The card is an ordinary form elicitation carrying the
        ``ask_user_question`` payload, so the pending index, session-list
        badge, web card and notifications show it like any other prompt.
        Nothing is parked: the verdict reaches the session later as a user
        message (see :func:`_resolve_elicitation`).

        :param request: The inbound request, used for identity extraction.
        :param session_id: Session that asks, e.g. ``"conv_abc123"``.
        :param body: ``{"questions": [{"question", "options", ...}]}``, the
            ``AskUserQuestion`` input shape, with an optional ``ask`` object
            (``kind``, ``blocked_ref``, ``urgency``, ``done_check``).
        :returns: ``{"question_id": "question_<hex>", "status": "waiting"}``.
        :raises OmnigentError: 404 if no session exists; 400 if no question
            has a text and at least one labelled option.
        """
        user_id = _get_user_id(request, auth_provider)
        access = await _require_access_and_level(
            user_id, session_id, LEVEL_EDIT, permission_store, conversation_store
        )
        if access.conversation is None:
            conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
            if conv is None:
                raise _session_not_found()
        ask_payload = _structured_ask_user_question(body)
        if ask_payload is None:
            raise OmnigentError(
                "questions must hold at least one question with a text and labelled options",
                code=ErrorCode.INVALID_INPUT,
            )
        try:
            ask_metadata = parse_ask_metadata(body.get("ask"))
        except ValueError as exc:
            raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc
        if ask_metadata is not None:
            ask_payload["ask"] = ask_metadata
        question_id = f"{QUESTION_ID_PREFIX}{secrets.token_hex(16)}"
        await _post_question_card(question_id, session_id, ask_payload, conversation_store)
        return {"question_id": question_id, "status": "waiting"}

    @router.post(
        "/sessions/{resolver_id}/questions/{question_id}/resolve",
        # Runner-side tool endpoint — hidden from the public API reference.
        include_in_schema=False,
        status_code=202,
        response_model=None,
    )
    async def resolve_descendant_question(
        request: Request,
        resolver_id: str,
        question_id: str,
        body: Annotated[Any, Body()] = None,
    ) -> dict[str, bool]:
        """
        Resolve a descendant session's question card on behalf of an ancestor session.

        The asking session is told in its message and in ``sys_read_answer`` that
        another session, not its user, resolved the card.

        :param request: The inbound request, used for identity extraction.
        :param resolver_id: The ancestor session resolving, e.g. ``"conv_parent1"``.
        :param question_id: The card's id, e.g. ``"question_0f3a..."``.
        :param body: ``{"session_id", "action": "dismiss" | "answer", "answers"?, "note"?}``;
            ``answers`` maps question id, text, header or 0-based index (``q0``/``0``)
            to a label (or list of labels).
        :returns: ``{"queued": False}``.
        :raises OmnigentError: 404 if a session is missing; 400 when the session is
            not a descendant of the resolver, is the resolver itself, has no open card
            with that id, an ``answers`` key matches no question, or the body is malformed.
        """
        user_id = _get_user_id(request, auth_provider)
        if not isinstance(body, dict):
            raise OmnigentError("body must be a JSON object", code=ErrorCode.INVALID_INPUT)
        child_id = body.get("session_id")
        action = body.get("action")
        answers = body.get("answers")
        note = body.get("note")
        if not isinstance(child_id, str) or not child_id:
            raise OmnigentError("session_id is required", code=ErrorCode.INVALID_INPUT)
        if action not in ("dismiss", "answer"):
            raise OmnigentError(
                "action must be 'dismiss' or 'answer'", code=ErrorCode.INVALID_INPUT
            )
        if action == "answer" and not (
            isinstance(answers, dict)
            and answers
            and all(
                isinstance(value, str)
                or (isinstance(value, list) and all(isinstance(item, str) for item in value))
                for value in answers.values()
            )
        ):
            raise OmnigentError(
                "answer needs a non-empty 'answers' mapping to a label or a list of labels",
                code=ErrorCode.INVALID_INPUT,
            )
        if note is not None and (not isinstance(note, str) or len(note) > MAX_RESOLVE_NOTE_CHARS):
            raise OmnigentError(
                f"note must be a string of at most {MAX_RESOLVE_NOTE_CHARS} characters",
                code=ErrorCode.INVALID_INPUT,
            )
        resolved_convs = []
        for session_id in (resolver_id, child_id):
            access = await _require_access_and_level(
                user_id, session_id, LEVEL_EDIT, permission_store, conversation_store
            )
            conv = access.conversation
            if conv is None:
                conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
                if conv is None:
                    raise _session_not_found()
            resolved_convs.append(conv)
        resolver_conv, target_conv = resolved_convs
        if target_conv.id == resolver_conv.id:
            if action == "answer":
                raise OmnigentError(
                    "A session cannot answer its own question; its user answers it",
                    code=ErrorCode.INVALID_INPUT,
                )
        else:
            ancestors = await asyncio.to_thread(
                _ancestor_session_ids, conversation_store, target_conv.id
            )
            if resolver_conv.id not in ancestors:
                if ORCHESTRATION_SOURCE_HEADER in request.headers:
                    source = await asyncio.to_thread(
                        require_private_orchestration,
                        request,
                        user_id,
                        conversation_store,
                        permission_store,
                        target_id=target_conv.id,
                    )
                    if source.id != resolver_conv.id:
                        raise OmnigentError(
                            "Orchestration source header must match the resolving session",
                            code=ErrorCode.FORBIDDEN,
                        )
                else:
                    raise OmnigentError(
                        "Only an ancestor session or an authorized orchestrating session can "
                        "resolve another session's question",
                        code=ErrorCode.INVALID_INPUT,
                    )
        if _own_pending_question(question_id, target_conv.id) is None:
            await open_questions.restore_session(conversation_store, target_conv.id)
        card = _own_pending_question(question_id, target_conv.id)
        if card is None:
            raise OmnigentError(
                "The session has no open question with that id", code=ErrorCode.INVALID_INPUT
            )
        if isinstance(answers, dict) and action == "answer":
            # An unmatched key would close the card with "(no answer)", which cannot be undone.
            answers = _normalize_answer_keys(
                answers, card["params"]["ask_user_question"]["questions"]
            )
        verdict = (
            {"action": "accept", "content": answers}
            if action == "answer"
            else {"action": "cancel"}
        )
        post_message = getattr(request.app.state, "post_server_message", None)
        await _answer_question(
            target_conv.id,
            question_id,
            verdict,
            conversation_store,
            (lambda text: post_message(target_conv.id, user_id, text)) if post_message else None,
            resolved_by=resolver_conv.id,
            note=note or None,
        )
        return {"queued": False}

    @router.post(
        "/sessions/pending-elicitations",
        # Runner-side tool endpoint — hidden from the public API reference.
        include_in_schema=False,
        response_model=None,
    )
    async def list_pending_elicitations(
        request: Request, body: _PendingElicitationsRequest
    ) -> dict[str, dict[str, list[dict[str, Any]]]]:
        """
        Return the open prompts of many sessions, as each one's snapshot lists them.

        ``sys_session_list`` reads a whole page here instead of one snapshot per
        session. A POST, since a page of ids does not fit in a URL; it changes nothing.

        :param request: The inbound request, used for identity extraction.
        :param body: The sessions to read.
        :returns: ``{"pending_elicitations": {session_id: [event, ...]}}``. A session
            that does not exist or the caller may not read is left out.
        """
        user_id = _require_user(request, auth_provider)

        def _read() -> dict[str, list[dict[str, Any]]]:
            with shared_read_scope():
                readable = list(dict.fromkeys(body.session_ids))
                if permission_store is not None:
                    allowed = filter_accessible_sessions(
                        user_id, readable, LEVEL_READ, permission_store, conversation_store
                    )
                    readable = [session_id for session_id in readable if session_id in allowed]
                conversations = conversation_store.get_conversations(readable)
                return _pending_elicitation_snapshots(
                    conversation_store, list(conversations.values())
                )

        return {"pending_elicitations": await asyncio.to_thread(_read)}

    @router.get(
        "/sessions/{session_id}/questions/{question_id}",
        # Runner-side tool endpoint — hidden from the public API reference.
        include_in_schema=False,
        response_model=None,
    )
    async def read_question_answer(
        request: Request,
        session_id: str,
        question_id: str,
    ) -> dict[str, Any]:
        """
        Return what the session's user answered on a ``sys_ask_user_question`` card.

        Only the card's resolution records an answer, so a message that merely
        starts with ``[answer to <id>]`` never shows up here as ``answered``.
        A card its user dismissed is not ``answered`` either: only an accept is.

        :param request: The inbound request, used for identity extraction.
        :param session_id: Session that asked, e.g. ``"conv_abc123"``.
        :param question_id: The id ``sys_ask_user_question`` returned,
            e.g. ``"question_0f3a..."``.
        :returns: ``{"question_id", "status"}`` with ``status`` ``"answered"``
            (plus ``action`` and ``choices``, label to choice), ``"resolved_by_session"``
            (the same fields plus ``resolved_by`` and ``note``) when an ancestor session
            resolved the card instead of the user, ``"cancelled"`` (``action`` and
            ``choices``) when the user dismissed or declined it, ``"waiting"`` while the card is
            open, or ``"unknown"`` for an id this session's user never answered.
        A request whose orchestration source header names another session is
        a coordinator reading a card in its fleet: it is answered only when the
        caller owns *session_id* outright (an owner grant on it or its root, no
        administrator bypass), so an edit share never exposes another user's cards.

        :raises OmnigentError: 404 if no session exists; 403 when another session
            asks about a session its user does not own.
        """
        user_id = _get_user_id(request, auth_provider)
        access = await _require_access_and_level(
            user_id, session_id, LEVEL_EDIT, permission_store, conversation_store
        )
        if access.conversation is None:
            conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
            if conv is None:
                raise _session_not_found()
        source_id = request.headers.get(ORCHESTRATION_SOURCE_HEADER)
        if source_id and source_id != session_id and permission_store is not None:
            if not user_id:
                raise OmnigentError(
                    "Reading another session's question requires ownership",
                    code=ErrorCode.FORBIDDEN,
                )
            try:
                await asyncio.to_thread(
                    require_owned_session,
                    session_id,
                    user_id,
                    conversation_store,
                    permission_store,
                    allow_archived=True,
                )
            except OmnigentError as exc:
                raise OmnigentError(
                    "Reading another session's question requires owning that session",
                    code=ErrorCode.FORBIDDEN,
                ) from exc
        answer = await question_answers.read(
            conversation_store, question_id, session_id=session_id
        )
        # What became of the scheduled-task changes the card asked about, if it did.
        result = await scheduled_task_proposals.read_result(
            conversation_store, session_id=session_id, question_id=question_id
        )
        proposal = {} if result is None else {"proposal": result}
        if answer is not None and answer.resolved_by:
            # Another session resolved it: never ``answered``, which means the user did.
            return {
                **proposal,
                "question_id": question_id,
                "status": "resolved_by_session",
                "resolved_by": answer.resolved_by,
                "action": answer.action,
                "choices": answer.choices,
                **({"note": answer.note} if answer.note else {}),
            }
        if answer is not None:
            return {
                **proposal,
                "question_id": question_id,
                # The web card's Cancel sends ``decline``, so only ``accept`` is an answer.
                "status": "answered" if answer.action == "accept" else "cancelled",
                "action": answer.action,
                "choices": answer.choices,
            }
        if _own_pending_question(question_id, session_id) is None:
            # Asked before a server restart: the card is only in the store.
            await open_questions.restore_session(conversation_store, session_id)
        waiting = _own_pending_question(question_id, session_id) is not None
        return {
            **(proposal if waiting else {}),
            "question_id": question_id,
            "status": "waiting" if waiting else "unknown",
        }

    @router.post("/sessions/{session_id}/child-question-answer", include_in_schema=False)
    async def answer_child_question_route(request: Request, session_id: str) -> dict[str, Any]:
        from omnigent.errors import ErrorCode, OmnigentError
        from omnigent.server.auth import RESERVED_USER_LOCAL
        from omnigent.server.child_questions import (
            answer_child_question,
            child_questions_enabled,
            disable_child_question,
        )
        from omnigent.server.routes._agent_origin import require_agent_origin

        user_id = _get_user_id(request, auth_provider)
        if auth_provider is not None and user_id is None:
            raise OmnigentError("Authentication required", code=ErrorCode.UNAUTHORIZED)
        caller = await asyncio.to_thread(
            require_agent_origin,
            request,
            action="Child question answers",
            owner=user_id or RESERVED_USER_LOCAL,
            auth_provider=auth_provider,
            conversation_store=conversation_store,
            permission_store=permission_store,
            required=True,
        )
        if caller is None or caller != session_id:
            raise OmnigentError("The caller must be the parent session.", code=ErrorCode.FORBIDDEN)
        from omnigent.server.routes._agent_origin import AgentOrigin

        origin = request.state.verified_agent_origin
        parent = origin.source if isinstance(origin, AgentOrigin) else None
        if parent is None:
            raise OmnigentError("The source session is unavailable.", code=ErrorCode.FORBIDDEN)
        payload = await read_preference_payload(
            request, CHILD_QUESTION_ANSWER_MAX_BYTES, action="Child question answer"
        )
        try:
            body = json.loads(payload)
        except (ValueError, RecursionError) as exc:
            raise HTTPException(422, "Invalid child question answer") from exc
        if not isinstance(body, dict):
            raise HTTPException(422, "Invalid child question answer")
        family = None
        child = None
        child_id = body.get("conversation_id")
        if isinstance(child_id, str):
            access = await _require_access_and_level(
                user_id,
                child_id,
                ELICITATION_RESOLVE_LEVEL,
                permission_store,
                conversation_store,
                label_keys=(),
                ancestry={parent.id: parent},
            )
            child = access.conversation
            if child is None:
                child = await asyncio.to_thread(
                    conversation_store.get_conversation, child_id, label_keys=()
                )
            if (
                child is None
                or child.parent_conversation_id != caller
                or child.root_conversation_id != parent.root_conversation_id
            ):
                raise OmnigentError(
                    "The caller must be the child's direct parent.", code=ErrorCode.FORBIDDEN
                )
            family = (child, parent)
        if not child_questions_enabled():
            return await disable_child_question(body)
        return await answer_child_question(
            caller,
            body,
            conversation_store,
            runner_router,
            family=family,
        )

    @router.get(
        "/sessions/{session_id}/elicitations/{elicitation_id}",
        # Internal elicitation flow — hidden from the public API reference.
        include_in_schema=False,
        response_model=None,
    )
    async def get_elicitation(
        request: Request,
        session_id: str,
        elicitation_id: str,
    ) -> dict[str, Any]:
        """
        Return the state of a pending elicitation as JSON.

        Used by the frontend's standalone approval page
        (``/approve/:sessionId/:elicitationId``) to fetch the
        elicitation prompt and render approve/reject controls.
        The payload is read from the in-memory
        :mod:`omnigent.runtime.pending_elicitations` index — no
        database persistence required.

        :param request: The inbound request, used for identity
            extraction.
        :param session_id: Session/conversation identifier,
            e.g. ``"conv_abc123"``.
        :param elicitation_id: Correlation id of the elicitation,
            e.g. ``"elicit_abc123"``.
        :returns: JSON with ``status`` (``"pending"`` or
            ``"resolved"``), and when pending: ``message``,
            ``phase``, ``policy_name``, ``content_preview``, ``created_at``. Native requests
            may include ``resolution`` (``"unanswered"`` or ``"confirmed"``)
            after clearing; absence alone does not prove native confirmation.
        :raises OmnigentError: 404 if the session does not exist.
        """
        user_id = _get_user_id(request, auth_provider)
        access = await _require_access_and_level(
            user_id, session_id, ELICITATION_RESOLVE_LEVEL, permission_store, conversation_store
        )
        if access.conversation is None:
            conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
            if conv is None:
                raise _session_not_found()

        found = pending_elicitations.lookup(elicitation_id, conversation_id=session_id)
        if found is None:
            resolution = pending_elicitations.native_resolution_for(session_id, elicitation_id)
            return {"status": "resolved", **({"resolution": resolution} if resolution else {})}

        _conv_id, event = found
        params_value = event.get("params")
        params = params_value if isinstance(params_value, dict) else {}
        if params.get("target_session_id") not in (None, session_id):
            return {"status": "resolved"}
        return {
            "status": "pending",
            "message": params.get("message", "Approval required"),
            "phase": params.get("phase", ""),
            "policy_name": params.get("policy_name", ""),
            "content_preview": params.get("content_preview", ""),
            "created_at": event.get("created_at"),
            **{
                key: params[key]
                for key in (
                    "native_delivery",
                    "permission_directories",
                    "file_edit",
                    "ask_user_question",
                )
                if key in params
            },
        }
