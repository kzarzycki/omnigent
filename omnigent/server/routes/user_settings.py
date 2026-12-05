"""Per-user settings the server applies on the caller's behalf (``/v1/settings``)."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Request

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.auth import AuthProvider
from omnigent.server.routes._auth_helpers import require_user
from omnigent.server.schemas import (
    InboxBadgeResponse,
    InboxBadgeSetting,
    SessionTitleInstructionsRequest,
    SessionTitleInstructionsResponse,
    ThinkingSummariesSetting,
)
from omnigent.server.server_config import SESSION_TITLE_INSTRUCTIONS_MAX_CHARS, InboxBadgeMode
from omnigent.stores.user_settings_store import UserSettingsStore


def create_user_settings_router(
    store: UserSettingsStore,
    auth_provider: AuthProvider | None = None,
    inbox_badge_default: InboxBadgeMode = "all",
) -> APIRouter:
    """Build the caller-scoped settings router.

    :param store: Where the settings persist.
    :param auth_provider: Identifies the caller; ``None`` is single-user mode.
    :param inbox_badge_default: Server default for the sidebar Inbox badge.
    :returns: A configured :class:`APIRouter`.
    """
    router = APIRouter()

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
