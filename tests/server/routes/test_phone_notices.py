"""``/v1/settings/phone-notices``: only the configured user can use it."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.requests import HTTPConnection

from omnigent.errors import OmnigentError
from omnigent.server import phone_push
from omnigent.server.auth import LEVEL_OWNER, LEVEL_READ, AuthProvider
from omnigent.server.phone_push_sender import PhonePushSender, load_topic
from omnigent.server.routes.phone_notices import create_phone_notices_router
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.user_settings_store import (
    PHONE_NOTICES_PREFERENCE_KEY,
    PhoneNotices,
    UserSettingsStore,
)

_ORIGIN = "https://omnigent.example"
_URL = "/v1/settings/phone-notices"


class _HeaderAuth(AuthProvider):
    """The user is whoever the header names; without it, nobody is signed in."""

    def get_user_id(self, request: HTTPConnection) -> str | None:
        return request.headers.get("X-Forwarded-Email")


class _Api:
    def __init__(self, client: httpx.AsyncClient, db_uri: str) -> None:
        self.client = client
        self.settings = UserSettingsStore(db_uri)
        self.conversations = SqlAlchemyConversationStore(db_uri)
        self.answer = httpx.Response(200, json={})
        self.sent: list[httpx.Request] = []

    def ntfy(self, request: httpx.Request) -> httpx.Response:
        self.sent.append(request)
        return self.answer

    async def call(
        self, method: str, user: str | None, path: str = "", **json: object
    ) -> httpx.Response:
        return await self.client.request(
            method,
            _URL + path,
            json=json or None,
            headers={"X-Forwarded-Email": user} if user else {},
        )


@pytest_asyncio.fixture()
async def api(db_uri: str, tmp_path: Path) -> AsyncIterator[_Api]:
    app = FastAPI()

    @app.exception_handler(OmnigentError)
    async def answer(_request: Request, exc: OmnigentError) -> JSONResponse:
        return JSONResponse({"message": exc.message}, status_code=exc.http_status)

    permissions = SqlAlchemyPermissionStore(db_uri)
    for user in ("alice", "bob"):
        permissions.ensure_user(user)
    token = tmp_path / "token"
    token.write_text("write-only")
    token.chmod(0o600)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        built = _Api(client, db_uri)
        app.include_router(
            create_phone_notices_router(built.settings, built.conversations, _HeaderAuth()),
            prefix="/v1",
        )
        push = phone_push.PhonePush(
            PhonePushSender(
                load_topic("https://ntfy.example/omnigent", token),
                transport=httpx.MockTransport(built.ntfy),
            ),
            owner="alice",
            settings=built.settings,
            conversations=built.conversations,
            projects=None,
            enabled=lambda: True,
        )
        phone_push.configure(push)
        yield built
        phone_push.configure(None)
        await push.close()


@pytest.mark.asyncio
async def test_the_user_turns_notices_on_changes_them_and_turns_them_off(api: _Api) -> None:
    before = await api.call("GET", "alice")
    assert before.json() == {
        "on": False,
        "topic_link": "ntfy://ntfy.example/omnigent",
        "last_sent_at": None,
        "failed_at": None,
        "failure": None,
    }
    assert (await api.call("PUT", "alice", app_origin=_ORIGIN)).status_code == 204
    assert (await api.call("GET", "alice")).json()["on"] is True
    changed = await api.call(
        "PUT", "alice", app_origin=_ORIGIN, filter="questions", hold_for_background_work=True
    )
    assert changed.status_code == 204
    assert api.settings.get_phone_notices(user_id="alice") == PhoneNotices(
        "questions", True, _ORIGIN
    )
    assert (await api.call("PUT", "alice", app_origin=_ORIGIN, link="web")).status_code == 204
    in_browser = api.settings.get_phone_notices(user_id="alice")
    assert in_browser is not None and in_browser.link == "web"
    assert (await api.call("PUT", "alice", app_origin=_ORIGIN, link="ftp")).status_code == 422

    assert (await api.call("DELETE", "alice")).status_code == 204
    assert (await api.call("GET", "alice")).json()["on"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(("user", "status"), [("bob", 404), (None, 401)])
async def test_nobody_else_can_read_change_or_test_them(
    api: _Api, user: str | None, status: int
) -> None:
    api.settings.save_phone_notices(PhoneNotices("all", False, _ORIGIN), user_id="alice")
    session = api.conversations.create_conversation(title="a").id
    for response in (
        await api.call("GET", user),
        await api.call("PUT", user, app_origin=_ORIGIN),
        await api.call("DELETE", user),
        await api.call("POST", user, "/test", app_origin=_ORIGIN, session_id=session),
    ):
        assert response.status_code == status
        assert "ntfy.example" not in response.text
    assert api.settings.get_phone_notices(user_id="alice") is not None
    assert api.settings.get_phone_notices(user_id="bob") is None
    assert api.sent == []


@pytest.mark.asyncio
async def test_a_test_notice_opens_one_of_the_users_own_sessions(api: _Api, db_uri: str) -> None:
    permissions = SqlAlchemyPermissionStore(db_uri)
    own, shared = (api.conversations.create_conversation(title=title).id for title in "ab")
    permissions.grant("alice", own, LEVEL_OWNER)
    permissions.grant("bob", shared, LEVEL_OWNER)
    permissions.grant("alice", shared, LEVEL_READ)
    for session in (shared, "f" * 32):
        refused = await api.call("POST", "alice", "/test", app_origin=_ORIGIN, session_id=session)
        assert refused.status_code == 404
    assert api.sent == []

    accepted = await api.call("POST", "alice", "/test", app_origin=_ORIGIN, session_id=own)
    assert accepted.json() == {"accepted": True, "failure": None}
    await api.call("POST", "alice", "/test", app_origin=_ORIGIN, session_id=own, link="web")
    assert [json.loads(request.content)["click"] for request in api.sent] == [
        f"omnigent://omnigent.example/c/{own}",
        f"{_ORIGIN}/c/{own}",
    ]

    api.answer = httpx.Response(403)
    refused = await api.call("POST", "alice", "/test", app_origin=_ORIGIN, session_id=own)
    assert refused.json() == {"accepted": False, "failure": "HTTP 403"}
    state = (await api.call("GET", "alice")).json()
    assert state["failure"] == "HTTP 403"
    assert state["failed_at"] >= state["last_sent_at"] > 0


@pytest.mark.asyncio
async def test_settings_stored_before_links_had_a_kind_still_open_the_app(api: _Api) -> None:
    stored = {"filter": "all", "hold_for_background_work": False, "app_origin": _ORIGIN}
    api.settings._write_value(
        PHONE_NOTICES_PREFERENCE_KEY, json.dumps(stored), user_id="alice", operation="test"
    )
    notices = api.settings.get_phone_notices(user_id="alice")
    assert notices is not None and notices.link == "app"


@pytest.mark.asyncio
async def test_an_address_the_apps_links_cannot_express_is_refused(api: _Api) -> None:
    response = await api.call("PUT", "alice", app_origin="http://192.168.1.5:6767")
    assert response.status_code == 400
    assert "https://host" in response.json()["message"]
    assert api.settings.get_phone_notices(user_id="alice") is None
