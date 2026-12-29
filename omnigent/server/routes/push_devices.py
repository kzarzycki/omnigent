"""Register the caller's phone for push notices (``/v1/push/devices``)."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.auth import AuthProvider
from omnigent.server.routes._auth_helpers import require_user
from omnigent.stores.push_device_store import (
    PUSH_TOKEN_MAX_BYTES,
    PushDevice,
    PushDeviceStore,
)


class PushDeviceRequest(BaseModel):
    """One phone's push token and what it wants to be told."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    platform: Literal["android", "ios"]
    # Google's tokens are printable ASCII, so characters are bytes.
    token: Annotated[str, Field(min_length=1, max_length=PUSH_TOKEN_MAX_BYTES, pattern="^[!-~]+$")]
    filter: Literal["all", "questions", "off"] = "all"
    hold_for_background_work: bool = False


def create_push_devices_router(
    store: PushDeviceStore,
    auth_provider: AuthProvider | None,
    *,
    available: Callable[[], bool],
) -> APIRouter:
    """
    Build the caller-scoped phone registration router.

    :param store: Where phones are kept.
    :param auth_provider: Identifies the caller; ``None`` is single-user mode.
    :param available: Whether this server sends push right now.
    :returns: A configured :class:`APIRouter`.
    """
    router = APIRouter()

    @router.put("/push/devices/{installation_id}", status_code=204)
    async def register_device(
        request: Request, installation_id: UUID, body: PushDeviceRequest
    ) -> Response:
        """Add the caller's phone, or replace its token and settings."""
        user_id = require_user(request, auth_provider)
        if not available():
            raise OmnigentError("Phone push is off on this server", code=ErrorCode.NOT_FOUND)
        device = PushDevice(
            platform=body.platform,
            token=body.token,
            notify_filter=body.filter,
            hold_for_background_work=body.hold_for_background_work,
        )
        await asyncio.to_thread(store.register, user_id, installation_id.hex, device)
        return Response(status_code=204)

    @router.delete("/push/devices/{installation_id}", status_code=204)
    async def unregister_device(request: Request, installation_id: UUID) -> Response:
        """Forget the caller's phone. Works while push is off, so sign-out always can."""
        user_id = require_user(request, auth_provider)
        await asyncio.to_thread(store.unregister, user_id, installation_id.hex)
        return Response(status_code=204)

    return router
