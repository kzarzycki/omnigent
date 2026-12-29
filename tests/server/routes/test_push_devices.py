"""``/v1/push/devices``: a user registers and forgets only their own phones."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.requests import HTTPConnection

from omnigent.errors import OmnigentError
from omnigent.server.auth import AuthProvider
from omnigent.server.routes.push_devices import create_push_devices_router
from omnigent.stores.push_device_store import (
    MAX_DEVICES_PER_USER,
    PushDevice,
    PushDeviceStore,
)

_PHONE = "11111111-1111-1111-1111-111111111111"
_OTHER_PHONE = "22222222-2222-2222-2222-222222222222"


class _HeaderAuth(AuthProvider):
    """The user is whoever the header names; without it, nobody is signed in."""

    def get_user_id(self, request: HTTPConnection) -> str | None:
        return request.headers.get("X-Forwarded-Email")


class _Api:
    def __init__(self, client: httpx.AsyncClient, store: PushDeviceStore) -> None:
        self.client = client
        self.store = store
        self.available = True

    async def put(
        self, user: str | None, phone: str = _PHONE, token: str = "token-a", **settings: object
    ) -> httpx.Response:
        return await self.client.put(
            f"/v1/push/devices/{phone}",
            json={"platform": "android", "token": token, **settings},
            headers={"X-Forwarded-Email": user} if user else {},
        )

    async def delete(self, user: str | None, phone: str = _PHONE) -> httpx.Response:
        return await self.client.delete(
            f"/v1/push/devices/{phone}", headers={"X-Forwarded-Email": user} if user else {}
        )

    def tokens(self, user: str) -> list[str]:
        return [device.token for device in self.store.list_for_user(user)]


@pytest_asyncio.fixture()
async def api(db_uri: str) -> AsyncIterator[_Api]:
    store = PushDeviceStore(db_uri)
    app = FastAPI()

    @app.exception_handler(OmnigentError)
    async def refuse(_request: Request, exc: OmnigentError) -> JSONResponse:
        return JSONResponse({"code": exc.code}, status_code=exc.http_status)

    holder: list[_Api] = []
    app.include_router(
        create_push_devices_router(store, _HeaderAuth(), available=lambda: holder[0].available),
        prefix="/v1",
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        holder.append(_Api(client, store))
        yield holder[0]


@pytest.mark.asyncio
async def test_registering_again_replaces_the_token_and_settings(api: _Api) -> None:
    assert (await api.put("alice")).status_code == 204
    changed = await api.put(
        "alice", token="token-b", filter="questions", hold_for_background_work=True
    )
    assert changed.status_code == 204
    assert api.store.list_for_user("alice") == [
        PushDevice("android", "token-b", "questions", True)
    ]

    assert (await api.delete("alice")).status_code == 204
    assert api.tokens("alice") == []


@pytest.mark.asyncio
async def test_another_user_cannot_change_or_delete_a_phone(api: _Api) -> None:
    await api.put("alice")
    assert (await api.put("bob", token="token-b")).status_code == 409
    assert (await api.delete("bob")).status_code == 204
    assert api.tokens("alice") == ["token-a"]
    assert api.tokens("bob") == []


@pytest.mark.asyncio
@pytest.mark.parametrize("phone", [_PHONE, _OTHER_PHONE])
async def test_a_token_registered_by_a_second_user_leaves_the_first(api: _Api, phone: str) -> None:
    await api.put("alice")
    assert (await api.put("bob", phone=phone)).status_code == 204
    assert api.tokens("alice") == []
    assert api.tokens("bob") == ["token-a"]


@pytest.mark.asyncio
async def test_a_caller_who_is_not_signed_in_is_refused(api: _Api) -> None:
    assert (await api.put(None)).status_code == 401
    assert (await api.delete(None)).status_code == 401


@pytest.mark.asyncio
async def test_push_off_refuses_a_phone_but_still_forgets_one(api: _Api) -> None:
    await api.put("alice")
    api.available = False
    assert (await api.put("alice", token="token-b")).status_code == 404
    assert api.tokens("alice") == ["token-a"]
    assert (await api.delete("alice")).status_code == 204
    assert api.tokens("alice") == []


@pytest.mark.asyncio
@pytest.mark.parametrize("token", ["", "with space", "x" * 4097, "é"])
async def test_a_malformed_token_is_refused(api: _Api, token: str) -> None:
    assert (await api.put("alice", token=token)).status_code == 422


@pytest.mark.asyncio
async def test_a_user_keeps_a_bounded_number_of_phones(
    api: _Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [0]
    monkeypatch.setattr("omnigent.stores.push_device_store.now_epoch", lambda: now[0])
    for number in range(MAX_DEVICES_PER_USER + 2):
        now[0] = number
        phone = f"{MAX_DEVICES_PER_USER + 2 - number:032x}"
        assert (await api.put("alice", phone=phone, token=f"token-{number}")).status_code == 204
    kept = api.tokens("alice")
    assert len(kept) == MAX_DEVICES_PER_USER
    assert "token-0" not in kept
    assert "token-1" not in kept


def test_a_logged_device_does_not_show_its_token() -> None:
    assert "token-a" not in repr(PushDevice("android", "token-a", "all", False))


def test_deleting_an_account_forgets_its_phones(db_uri: str, tmp_path: Path) -> None:
    from omnigent.server.accounts_store import SqlAlchemyAccountStore

    accounts = SqlAlchemyAccountStore(db_uri)
    accounts.create_user_with_password("root", "hash", is_admin=True)
    accounts.create_user_with_password("alice", "hash")
    store = PushDeviceStore(db_uri)
    store.register("alice", "1" * 32, PushDevice("android", "token-a", "all", False))
    assert accounts.delete_user("alice") is True
    assert store.list_for_user("alice") == []
