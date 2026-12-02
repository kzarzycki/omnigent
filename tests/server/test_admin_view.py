from __future__ import annotations

import asyncio
from collections.abc import MutableMapping
from typing import Any

import pytest

from omnigent.server.auth import AdminViewMiddleware, effective_admin, session_admin
from omnigent.server.permissions import resolved_allows, resolved_level
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["http", "websocket"])
async def test_admin_view_is_scoped_to_each_connection(transport: str, db_uri: str) -> None:
    store = SqlAlchemyPermissionStore(db_uri)
    store.ensure_user("admin", is_admin=True)
    access = store.resolve_access("admin", "0" * 32)

    async def connection(scope, receive, send):
        await asyncio.sleep(0)
        enabled = scope["expected"]
        assert store.is_admin("admin")
        assert store.resolve_access("admin", "0" * 32) == access
        assert resolved_allows(access, 1) is enabled
        assert resolved_level(access) == (4 if enabled else None)
        assert await asyncio.to_thread(effective_admin, True) is enabled
        assert not effective_admin(False)

    async def receive() -> dict[str, Any]:
        return {}

    async def send(message: MutableMapping[str, Any]) -> None:
        return None

    middleware = AdminViewMiddleware(connection)
    await asyncio.gather(
        *(
            middleware({"type": transport, "headers": headers, "expected": enabled}, receive, send)
            for headers, enabled in [
                ([], True),
                ([(b"cookie", b"omnigent_admin_view=off")], False),
                ([(b"cookie", b"omnigent_admin_view=on")], True),
            ]
        )
    )
    assert effective_admin(True)


@pytest.mark.parametrize(
    ("env", "config", "expected"),
    [
        (None, None, "owner"),
        (None, {"admins": {"session_access": "grant"}}, "grant"),
        ("owner", {"admins": {"session_access": "grant"}}, "owner"),
        (" GRANT ", None, "grant"),
        ("", {"admins": {"session_access": "grant"}}, "grant"),
        ("", None, "owner"),
    ],
)
def test_admin_session_access_resolution(
    monkeypatch: pytest.MonkeyPatch, env: str | None, config: dict | None, expected: str
) -> None:
    from omnigent.server import server_config

    server_config._configured_admin_session_access.cache_clear()
    monkeypatch.setattr(server_config, "load_server_config", lambda: config or {})
    if env is None:
        monkeypatch.delenv("OMNIGENT_ADMIN_SESSION_ACCESS", raising=False)
    else:
        monkeypatch.setenv("OMNIGENT_ADMIN_SESSION_ACCESS", env)
    try:
        assert server_config.admin_session_access() == expected
        assert session_admin(True) is (expected == "owner")
        assert not session_admin(False)
    finally:
        server_config._configured_admin_session_access.cache_clear()


@pytest.mark.parametrize(
    ("env", "config"),
    [
        ("bogus", {"admins": {"session_access": "grant"}}),
        (None, {"admins": {"session_access": "granted"}}),
        (None, {"admins": {"session_access": True}}),
        (None, {"admins": {"session_access": ["grant"]}}),
    ],
)
def test_admin_session_access_rejects_invalid_value(
    monkeypatch: pytest.MonkeyPatch, env: str | None, config: dict
) -> None:
    from omnigent.server import server_config

    server_config._configured_admin_session_access.cache_clear()
    monkeypatch.setattr(server_config, "load_server_config", lambda: config)
    if env is None:
        monkeypatch.delenv("OMNIGENT_ADMIN_SESSION_ACCESS", raising=False)
    else:
        monkeypatch.setenv("OMNIGENT_ADMIN_SESSION_ACCESS", env)
    try:
        with pytest.raises(
            ValueError,
            match=r"(admins\.session_access|OMNIGENT_ADMIN_SESSION_ACCESS).*owner or grant",
        ):
            server_config.admin_session_access()
    finally:
        server_config._configured_admin_session_access.cache_clear()
