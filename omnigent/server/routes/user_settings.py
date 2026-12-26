"""Per-user settings the server applies on the caller's behalf (``/v1/settings``)."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Request

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.server.auth import AuthProvider
from omnigent.server.mcp_identity import runner_authorized
from omnigent.server.permissions import session_memory_owner_id
from omnigent.server.routes._auth_helpers import require_user
from omnigent.server.routes.memory import _MemoryPreferenceRoute
from omnigent.server.schemas import (
    InboxBadgeResponse,
    InboxBadgeSetting,
    ManagedMemorySettings,
    SessionTitleInstructionsRequest,
    SessionTitleInstructionsResponse,
    ThinkingSummariesSetting,
)
from omnigent.server.server_config import SESSION_TITLE_INSTRUCTIONS_MAX_CHARS, InboxBadgeMode
from omnigent.stores.conversation_store import ConversationStore
from omnigent.stores.permission_store import PermissionStore
from omnigent.stores.user_settings_store import UserSettingsStore


def create_user_settings_router(
    store: UserSettingsStore,
    auth_provider: AuthProvider | None = None,
    inbox_badge_default: InboxBadgeMode = "all",
    *,
    conversation_store: ConversationStore | None = None,
    permission_store: PermissionStore | None = None,
) -> APIRouter:
    """Build the caller-scoped settings router.

    :param store: Where the settings persist.
    :param auth_provider: Identifies the caller; ``None`` is single-user mode.
    :param inbox_badge_default: Server default for the sidebar Inbox badge.
    :param conversation_store: Validates the runner binding for launch-time reads.
    :param permission_store: Resolves the session owner on multi-user servers.
    :returns: A configured :class:`APIRouter`.
    """
    router = APIRouter()
    memory_router = APIRouter(route_class=_MemoryPreferenceRoute)

    def read_memory_choice(request: Request) -> bool:
        source = (request.headers.get(ORCHESTRATION_SOURCE_HEADER) or "").strip()
        if source and permission_store is not None:
            # A bound runner may have no user credential, or one for a different user.
            if conversation_store is None:
                raise OmnigentError("Session lookup unavailable", code=ErrorCode.FORBIDDEN)
            session = conversation_store.get_conversation(source)
            if session is None or not runner_authorized(request, session, bound_only=True):
                raise OmnigentError("Session runner required", code=ErrorCode.FORBIDDEN)
            owner = session_memory_owner_id(conversation_store, session)
            if not owner.complete or owner.user_id is None:
                raise OmnigentError("Session owner unavailable", code=ErrorCode.FORBIDDEN)
            user_id = owner.user_id
        else:
            user_id = require_user(request, auth_provider)
        if source:
            return store.get_managed_memory_enabled(user_id=user_id, strict=True)
        return store.get_managed_memory_enabled(user_id=user_id)

    @memory_router.get("/settings/managed-memory", response_model=ManagedMemorySettings)
    async def get_managed_memory(request: Request) -> ManagedMemorySettings:
        enabled = await asyncio.to_thread(read_memory_choice, request)
        return ManagedMemorySettings(enabled=enabled)

    @memory_router.put("/settings/managed-memory", response_model=ManagedMemorySettings)
    async def save_managed_memory(
        request: Request, body: ManagedMemorySettings
    ) -> ManagedMemorySettings:
        user_id = require_user(request, auth_provider)
        enabled = await asyncio.to_thread(
            store.save_managed_memory_enabled, body.enabled, user_id=user_id
        )
        return ManagedMemorySettings(enabled=enabled)

    router.include_router(memory_router)

    @router.get(
        "/settings/session-title-instructions",
        response_model=SessionTitleInstructionsResponse,
    )
    async def get_session_title_instructions(
        request: Request,
    ) -> SessionTitleInstructionsResponse:
        """Read the caller's own title instructions."""
        user_id = require_user(request, auth_provider)
        instructions = await asyncio.to_thread(
            store.get_session_title_instructions, user_id=user_id
        )
        return SessionTitleInstructionsResponse(
            instructions=instructions, max_chars=SESSION_TITLE_INSTRUCTIONS_MAX_CHARS
        )

    @router.put(
        "/settings/session-title-instructions",
        response_model=SessionTitleInstructionsResponse,
    )
    async def save_session_title_instructions(
        request: Request, body: SessionTitleInstructionsRequest
    ) -> SessionTitleInstructionsResponse:
        """Save or clear the caller's title instructions."""
        user_id = require_user(request, auth_provider)
        try:
            instructions = await asyncio.to_thread(
                store.save_session_title_instructions, body.instructions, user_id=user_id
            )
        except ValueError as exc:
            raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc
        return SessionTitleInstructionsResponse(
            instructions=instructions, max_chars=SESSION_TITLE_INSTRUCTIONS_MAX_CHARS
        )

    @router.get("/settings/thinking-summaries", response_model=ThinkingSummariesSetting)
    async def get_thinking_summaries(request: Request) -> ThinkingSummariesSetting:
        """Read whether the caller's sessions ask for thinking summaries."""
        user_id = require_user(request, auth_provider)
        enabled = await asyncio.to_thread(store.get_thinking_summaries, user_id=user_id)
        return ThinkingSummariesSetting(enabled=enabled)

    @router.put("/settings/thinking-summaries", response_model=ThinkingSummariesSetting)
    async def save_thinking_summaries(
        request: Request, body: ThinkingSummariesSetting
    ) -> ThinkingSummariesSetting:
        """Turn the caller's thinking summaries on or off."""
        user_id = require_user(request, auth_provider)
        enabled = await asyncio.to_thread(
            store.save_thinking_summaries, body.enabled, user_id=user_id
        )
        return ThinkingSummariesSetting(enabled=enabled)

    @router.get("/settings/inbox-badge", response_model=InboxBadgeResponse)
    async def get_inbox_badge(request: Request) -> InboxBadgeResponse:
        """Read the caller's Inbox badge choice and the server default."""
        user_id = require_user(request, auth_provider)
        mode = await asyncio.to_thread(store.get_inbox_badge, user_id=user_id)
        return InboxBadgeResponse(
            mode=mode, default=inbox_badge_default, effective=mode or inbox_badge_default
        )

    @router.put("/settings/inbox-badge", response_model=InboxBadgeResponse)
    async def save_inbox_badge(request: Request, body: InboxBadgeSetting) -> InboxBadgeResponse:
        """Save the caller's Inbox badge choice; ``null`` clears it."""
        user_id = require_user(request, auth_provider)
        mode = await asyncio.to_thread(store.save_inbox_badge, body.mode, user_id=user_id)
        return InboxBadgeResponse(
            mode=mode, default=inbox_badge_default, effective=mode or inbox_badge_default
        )

    return router
