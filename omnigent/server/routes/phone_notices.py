"""Turn notices on the caller's phone on and off (``/v1/settings/phone-notices``)."""

from __future__ import annotations

import asyncio
from typing import Annotated, Literal

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server import phone_push
from omnigent.server.auth import AuthProvider
from omnigent.server.routes._auth_helpers import require_user
from omnigent.stores.conversation_store import ConversationStore
from omnigent.stores.user_settings_store import PhoneLink, PhoneNotices, UserSettingsStore

_Origin = Annotated[str, Field(min_length=1, max_length=512)]


class PhoneNoticesRequest(BaseModel):
    """What to hear about, and what a notice opens on the phone."""

    model_config = ConfigDict(extra="forbid")

    filter: Literal["all", "questions", "off"] = "all"
    hold_for_background_work: bool = False
    app_origin: _Origin
    link: PhoneLink = "app"


class PhoneNoticesResponse(BaseModel):
    """The caller's phone notices, and whether the last ones got through."""

    on: bool
    # Opens the topic in the ntfy app; null when the server knows it only as a local address.
    topic_link: str | None
    # Since the server started, in epoch seconds. A failure is cleared by the next success.
    last_sent_at: int | None
    failed_at: int | None
    failure: str | None


class PhoneNoticeTestRequest(BaseModel):
    """Which of the caller's sessions the test notice opens."""

    model_config = ConfigDict(extra="forbid")

    session_id: Annotated[str, Field(min_length=1, max_length=128)]
    app_origin: _Origin
    link: PhoneLink = "app"


class PhoneNoticeTestResponse(BaseModel):
    """Whether ntfy accepted the notice. Only the phone's user knows if it arrived."""

    accepted: bool
    failure: str | None


def create_phone_notices_router(
    store: UserSettingsStore,
    conversations: ConversationStore,
    auth_provider: AuthProvider | None,
) -> APIRouter:
    """
    Build the router for the one user this server can notify; anyone else gets a 404.

    :param store: Where the setting is kept.
    :param conversations: Checks who owns the test notice's session.
    :param auth_provider: Identifies the caller; ``None`` is single-user mode.
    :returns: A configured :class:`APIRouter`.
    """
    router = APIRouter()

    def offered(request: Request) -> tuple[phone_push.PhonePush, str | None]:
        user_id = require_user(request, auth_provider)
        push = phone_push.current()
        if push is None or not push.offered_to(user_id):
            raise OmnigentError(
                "Phone notices aren't available to you on this server", code=ErrorCode.NOT_FOUND
            )
        return push, user_id

    def check_origin(origin: str) -> None:
        try:
            phone_push.session_link(origin, "", "app")
        except ValueError as exc:
            raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc

    async def save(
        push: phone_push.PhonePush, user_id: str | None, notices: PhoneNotices | None
    ) -> Response:
        await asyncio.to_thread(store.save_phone_notices, notices, user_id=user_id)
        push.settings_changed(notices)
        return Response(status_code=204)

    @router.get("/settings/phone-notices", response_model=PhoneNoticesResponse)
    async def get_phone_notices(request: Request) -> PhoneNoticesResponse:
        """Read whether notices are on, and whether they get through to ntfy."""
        push, user_id = offered(request)
        notices = await asyncio.to_thread(store.get_phone_notices, user_id=user_id)
        return PhoneNoticesResponse(
            on=notices is not None,
            topic_link=push.sender.topic.app_link,
            last_sent_at=push.record.last_sent_at,
            failed_at=push.record.failed_at,
            failure=push.record.failure,
        )

    @router.put("/settings/phone-notices", status_code=204)
    async def turn_on_phone_notices(request: Request, body: PhoneNoticesRequest) -> Response:
        """Turn notices on, or change what they are about."""
        push, user_id = offered(request)
        check_origin(body.app_origin)
        return await save(push, user_id, PhoneNotices(**body.model_dump()))

    @router.delete("/settings/phone-notices", status_code=204)
    async def turn_off_phone_notices(request: Request) -> Response:
        """Turn notices off."""
        push, user_id = offered(request)
        return await save(push, user_id, None)

    @router.post("/settings/phone-notices/test", response_model=PhoneNoticeTestResponse)
    async def test_phone_notices(
        request: Request, body: PhoneNoticeTestRequest
    ) -> PhoneNoticeTestResponse:
        """Send a notice now that opens one of the caller's sessions."""
        push, _ = offered(request)
        check_origin(body.app_origin)

        def own_session() -> bool:
            session = conversations.get_conversation(body.session_id)
            return session is not None and push.owns(session)

        if not await asyncio.to_thread(own_session):
            raise OmnigentError("Session not found", code=ErrorCode.NOT_FOUND)
        failure = await push.send_test(body.session_id, body.app_origin, body.link)
        return PhoneNoticeTestResponse(accepted=failure is None, failure=failure)

    return router
