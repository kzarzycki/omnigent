"""Session telemetry timeline routes: usage snapshots and wait/idle transitions."""

from __future__ import annotations

import asyncio
from typing import Literal

from fastapi import APIRouter, Query, Request

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.auth import LEVEL_EDIT, LEVEL_READ, AuthProvider
from omnigent.server.routes._auth_helpers import require_access as _require_access
from omnigent.server.routes._auth_helpers import require_user as _require_user
from omnigent.server.routes._errors import session_not_found as _session_not_found
from omnigent.server.schemas import (
    SessionUsageSnapshot,
    SessionUsageTimelineResponse,
    SessionWaitStateRequest,
    SessionWaitStateResponse,
    SessionWaitTimelineResponse,
    SessionWaitTransition,
)
from omnigent.stores import ConversationStore
from omnigent.stores.conversation_store import UsageSnapshot, WaitTransition
from omnigent.stores.permission_store import PermissionStore
from omnigent.util.uuid import InvalidUuidError, uuid_to_bytes


def _validate_cursor(after_ms: int | None, after_id: str | None) -> None:
    if after_id is None:
        return
    if after_ms is None:
        raise OmnigentError("after_id requires after_ms", code=ErrorCode.INVALID_INPUT)
    try:
        uuid_to_bytes(after_id)
    except InvalidUuidError as exc:
        raise OmnigentError("Invalid after_id cursor", code=ErrorCode.INVALID_INPUT) from exc


def _usage_snapshot_schema(snapshot: UsageSnapshot) -> SessionUsageSnapshot:
    return SessionUsageSnapshot(
        id=snapshot.id,
        recorded_at_ms=snapshot.recorded_at_ms,
        turn_index=snapshot.turn_index,
        response_id=snapshot.response_id,
        model=snapshot.model,
        input_tokens=snapshot.input_tokens,
        output_tokens=snapshot.output_tokens,
        cache_read_input_tokens=snapshot.cache_read_input_tokens,
        cache_creation_input_tokens=snapshot.cache_creation_input_tokens,
        reasoning_output_tokens=snapshot.reasoning_output_tokens,
        cost_usd=snapshot.cost_usd,
        context_tokens=snapshot.context_tokens,
        context_window=snapshot.context_window,
        cumulative_cost_usd=snapshot.cumulative_cost_usd,
        source=snapshot.source,
    )


def _wait_transition_schema(transition: WaitTransition) -> SessionWaitTransition:
    duration_seconds = (
        round(max(0, transition.ended_at_ms - transition.started_at_ms) / 1000.0, 3)
        if transition.ended_at_ms is not None
        else None
    )
    return SessionWaitTransition(
        id=transition.id,
        started_at_ms=transition.started_at_ms,
        ended_at_ms=transition.ended_at_ms,
        duration_seconds=duration_seconds,
        wait_kind=transition.wait_kind,
        target_id=transition.target_id,
        wake_trigger=transition.wake_trigger,
        detail=transition.detail,
    )


def register_telemetry_routes(
    router: APIRouter,
    *,
    conversation_store: ConversationStore,
    auth_provider: AuthProvider | None = None,
    permission_store: PermissionStore | None = None,
) -> None:
    """Register per-session usage timeline and wait-transition routes on *router*."""

    @router.get("/sessions/{session_id}/usage-timeline")
    async def get_session_usage_timeline(
        request: Request,
        session_id: str,
        limit: int = Query(default=200, ge=1, le=1000),
        after_ms: int | None = Query(default=None),
        after_id: str | None = Query(default=None),
        order: Literal["asc", "desc"] = Query(default="asc"),
    ) -> SessionUsageTimelineResponse:
        """Return per-turn usage snapshots for *session_id*."""
        user_id = _require_user(request, auth_provider)
        await _require_access(
            user_id, session_id, LEVEL_READ, permission_store, conversation_store
        )
        _validate_cursor(after_ms, after_id)
        if await asyncio.to_thread(conversation_store.get_conversation, session_id) is None:
            raise _session_not_found()
        snapshots, has_more, total_count = await asyncio.to_thread(
            conversation_store.list_usage_snapshots,
            session_id,
            limit=limit,
            after_ms=after_ms,
            after_id=after_id,
            order=order,
        )
        return SessionUsageTimelineResponse(
            session_id=session_id,
            data=[_usage_snapshot_schema(snapshot) for snapshot in snapshots],
            has_more=has_more,
            total_snapshots=total_count,
        )

    @router.get("/sessions/{session_id}/wait-transitions")
    async def get_session_wait_transitions(
        request: Request,
        session_id: str,
        limit: int = Query(default=200, ge=1, le=1000),
        after_ms: int | None = Query(default=None),
        after_id: str | None = Query(default=None),
        order: Literal["asc", "desc"] = Query(default="asc"),
    ) -> SessionWaitTimelineResponse:
        """Return structured wait/idle transition intervals for *session_id*."""
        user_id = _require_user(request, auth_provider)
        await _require_access(
            user_id, session_id, LEVEL_READ, permission_store, conversation_store
        )
        _validate_cursor(after_ms, after_id)
        if await asyncio.to_thread(conversation_store.get_conversation, session_id) is None:
            raise _session_not_found()
        transitions, has_more = await asyncio.to_thread(
            conversation_store.list_wait_transitions,
            session_id,
            limit=limit,
            after_ms=after_ms,
            after_id=after_id,
            order=order,
        )
        return SessionWaitTimelineResponse(
            session_id=session_id,
            data=[_wait_transition_schema(item) for item in transitions],
            has_more=has_more,
        )

    @router.post("/sessions/{session_id}/wait-state")
    async def post_session_wait_state(
        request: Request,
        session_id: str,
        body: SessionWaitStateRequest,
    ) -> SessionWaitStateResponse:
        """Explicitly open or close a structured wait state for *session_id*."""
        user_id = _require_user(request, auth_provider)
        await _require_access(
            user_id, session_id, LEVEL_EDIT, permission_store, conversation_store
        )
        if await asyncio.to_thread(conversation_store.get_conversation, session_id) is None:
            raise _session_not_found()
        if body.state == "waiting":
            if body.wait_kind is None:
                raise OmnigentError(
                    "wait_kind is required when state is 'waiting'",
                    code=ErrorCode.INVALID_INPUT,
                )
            transition = await asyncio.to_thread(
                conversation_store.record_wait_transition,
                session_id,
                wait_kind=body.wait_kind,
                target_id=body.target_id,
                detail=body.detail,
            )
            return SessionWaitStateResponse(
                closed=False,
                transition=_wait_transition_schema(transition),
            )
        closed = await asyncio.to_thread(
            conversation_store.close_wait_transition,
            session_id,
            wake_trigger=body.wake_trigger or "explicit_resume",
        )
        return SessionWaitStateResponse(
            closed=closed is not None,
            transition=_wait_transition_schema(closed) if closed is not None else None,
        )
