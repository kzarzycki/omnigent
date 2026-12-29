"""Sliding renewal of browser session cookies, over HTTP against the real app.

Time is set through the tokens: each test signs a session that began and ends when it needs.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import jwt
import pytest
from fastapi.testclient import TestClient

from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.accounts_config import AccountsConfig
from omnigent.server.accounts_store import SqlAlchemyAccountStore
from omnigent.server.app import create_app
from omnigent.server.auth import UnifiedAuthProvider
from omnigent.server.feature_flags import resolve_feature_flags
from omnigent.server.oidc import OIDCConfig
from omnigent.server.passwords import hash_password
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

pytestmark = pytest.mark.usefixtures("runtime_init")

_SECRET = b"s" * 32
_COOKIE = "ap_session"
_HOUR = 3600
_DAY = 24 * _HOUR
_TTL_HOURS = 8
_ORIGIN = "http://localhost:8000"
_PASSWORD = "old-password-123"  # pragma: allowlist secret
_NEW_PASSWORD = "new-password-123"  # pragma: allowlist secret


class _Server:
    """The app in one sign-in mode, and a browser without a session."""

    def __init__(self, browser: TestClient, mode: str, generation: str | None) -> None:
        self.browser = browser
        self.mode = mode
        self.generation = generation

    def session(self, *, age: int, left: int, **claims: Any) -> dict[str, Any]:
        """Claims of a session signed in *age* seconds ago with *left* seconds to go."""
        now = int(time.time())
        payload = {"sub": "alice", "provider": self.mode, "iat": now - age, "exp": now + left}
        if self.generation is not None:
            payload["account_generation"] = self.generation
        return payload | claims

    def me(self, claims: dict[str, Any]) -> tuple[int, dict[str, Any] | None]:
        """Load the page with the session *claims*: the status and any renewed claims."""
        self.browser.cookies.clear()
        self.browser.cookies.set(_COOKIE, jwt.encode(claims, _SECRET, algorithm="HS256"))
        response = self.browser.get("/v1/me")
        renewed = response.cookies.get(_COOKIE)
        if renewed is None:
            return response.status_code, None
        assert response.headers["cache-control"] == "no-store"
        return response.status_code, jwt.decode(renewed, _SECRET, algorithms=["HS256"])


@contextmanager
def _serve(
    db_uri: str, tmp_path: Path, mode: str = "accounts", *, on: bool = True
) -> Iterator[_Server]:
    accounts = SqlAlchemyAccountStore(db_uri)
    generation = None
    if mode == "accounts":
        provider = UnifiedAuthProvider(
            source="accounts",
            accounts_config=AccountsConfig(
                cookie_secret=_SECRET,
                session_ttl_hours=_TTL_HOURS,
                base_url=_ORIGIN,
                init_admin_password=None,
                invite_ttl_seconds=3600,
                magic_ttl_seconds=300,
            ),
        )
        generation = accounts.create_user_with_password(
            "alice", hash_password(_PASSWORD), is_admin=True
        ).account_generation
    else:
        provider = UnifiedAuthProvider(
            source="oidc",
            oidc_config=OIDCConfig(
                issuer="https://github.com",
                client_id="cid",
                client_secret="secret",  # pragma: allowlist secret
                redirect_uri=f"{_ORIGIN}/auth/callback",
                cookie_secret=_SECRET,
                scopes="read:user user:email",
                session_ttl_hours=_TTL_HOURS,
                logout_redirect_uri=None,
                allowed_domains=None,
                provider_type="github",
                authorization_endpoint="https://github.com/login/oauth/authorize",
                token_endpoint="https://github.com/login/oauth/access_token",
                jwks_uri=None,
                userinfo_endpoint="https://api.github.com/user",
                allow_invites=False,
            ),
        )
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    features = "sliding_browser_sessions" if on else "-sliding_browser_sessions"
    app = create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifacts,
        agent_cache=AgentCache(artifact_store=artifacts, cache_dir=tmp_path / "cache"),
        permission_store=SqlAlchemyPermissionStore(db_uri),
        auth_provider=provider,
        account_store=accounts if mode == "accounts" else None,
        feature_flags=resolve_feature_flags({"OMNIGENT_FEATURES": features}),
    )
    with TestClient(app, base_url=_ORIGIN) as browser:
        yield _Server(browser, mode, generation)


def _lasts(claims: dict[str, Any] | None, seconds: int) -> bool:
    return claims is not None and abs(claims["exp"] - time.time() - seconds) < 60


def test_used_session_outlives_its_expiry(db_uri: str, tmp_path: Path) -> None:
    with _serve(db_uri, tmp_path) as server:
        old = server.session(age=5 * _HOUR, left=3 * _HOUR)
        status, renewed = server.me(old)
        assert status == 200
        assert _lasts(renewed, _TTL_HOURS * _HOUR)
        assert renewed["iat"] == old["iat"]
        # The cookie lives exactly as long as its token, with a sign-in's attributes.
        [cookie] = [c for c in server.browser.cookies.jar if c.value != "" and c.expires]
        assert abs(cookie.expires - renewed["exp"]) <= 2
        assert cookie.has_nonstandard_attr("HttpOnly")
        assert cookie.path == "/"
        # The renewed session signs in by itself, and is too fresh to renew again.
        assert server.me(renewed) == (200, None)

        # The first half of the lifetime changes nothing.
        assert server.me(server.session(age=3 * _HOUR, left=5 * _HOUR)) == (200, None)
        # Unused for a whole lifetime, a session ends.
        assert server.me(server.session(age=9 * _HOUR, left=-1)) == (401, None)


def test_flag_off_changes_nothing(db_uri: str, tmp_path: Path) -> None:
    with _serve(db_uri, tmp_path, on=False) as server:
        assert server.me(server.session(age=7 * _HOUR, left=_HOUR)) == (200, None)
        info = server.browser.get("/v1/info").json()
        assert info["features"]["sliding_browser_sessions"] is False


def test_renewed_session_is_not_a_fresh_sign_in(
    db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OMNIGENT_DEVICE_GRANT_ENABLED", "1")
    with _serve(db_uri, tmp_path) as server:
        begun = server.browser.post("/oauth/device/authorize", json={"client_id": "slack"})
        user_code = begun.json()["user_code"]
        # Renewed after the request began, so a moved sign-in time would pass the check.
        _, renewed = server.me(server.session(age=5 * _HOUR, left=3 * _HOUR))
        assert renewed is not None

        page = server.browser.get(
            "/oauth/device", params={"user_code": user_code}, follow_redirects=False
        )
        assert page.status_code == 302
        assert "reauth=1" in page.headers["location"]
        approval = server.browser.post(
            "/oauth/device/approve", data={"user_code": user_code}, headers={"Origin": _ORIGIN}
        )
        assert "too old to approve" in approval.text


def test_maximum_ends_a_used_session(
    db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OMNIGENT_SESSION_MAX_LIFETIME_DAYS", "30")
    with _serve(db_uri, tmp_path) as server:
        # Two hours before the maximum, a renewal lasts those two hours and no longer.
        _, renewed = server.me(server.session(age=30 * _DAY - 2 * _HOUR, left=_HOUR))
        assert _lasts(renewed, 2 * _HOUR)
        assert server.me(renewed) == (200, None)
        # A session already past it isn't extended.
        assert server.me(server.session(age=31 * _DAY, left=_HOUR)) == (200, None)


@pytest.mark.parametrize("mode", ["ACCOUNTS", "OIDC"])
def test_maximum_shortens_the_configured_lifetime(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    config = {
        "OMNIGENT_ACCOUNTS_BASE_URL": _ORIGIN,
        "OMNIGENT_OIDC_ISSUER": "https://github.com",
        "OMNIGENT_OIDC_CLIENT_ID": "cid",
        "OMNIGENT_OIDC_CLIENT_SECRET": "secret",  # pragma: allowlist secret
        "OMNIGENT_OIDC_REDIRECT_URI": f"{_ORIGIN}/auth/callback",
        f"OMNIGENT_{mode}_COOKIE_SECRET": _SECRET.hex(),
        f"OMNIGENT_{mode}_SESSION_TTL_HOURS": "720",
    }
    for name, value in config.items():
        monkeypatch.setenv(name, value)
    read = AccountsConfig.from_env if mode == "ACCOUNTS" else OIDCConfig.from_env

    assert read().session_ttl_hours == 720
    monkeypatch.setenv("OMNIGENT_SESSION_MAX_LIFETIME_DAYS", "7")
    assert read().session_ttl_hours == 7 * 24


@pytest.mark.parametrize("value", ["0", "-1", "1.5", "a week", "²"])
def test_bad_maximum_fails_at_startup(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("OMNIGENT_SESSION_MAX_LIFETIME_DAYS", value)
    with pytest.raises(RuntimeError, match="OMNIGENT_SESSION_MAX_LIFETIME_DAYS"):
        UnifiedAuthProvider(source="header", local_single_user=False)


def test_only_a_person_s_cookie_renews(db_uri: str, tmp_path: Path) -> None:
    with _serve(db_uri, tmp_path) as server:
        due = server.session(age=7 * _HOUR, left=_HOUR)
        # The same session renews as a cookie, not as a bearer token.
        assert server.me(due)[1] is not None
        server.browser.cookies.clear()
        bearer = {"Authorization": f"Bearer {jwt.encode(due, _SECRET, algorithm='HS256')}"}
        response = server.browser.get("/v1/me", headers=bearer)
        assert (response.status_code, "set-cookie" in response.headers) == (200, False)

        # A token issued for anything else doesn't renew, even as the cookie.
        for claims in (
            {"actor": "runner"},
            {"grant_id": "g1", "act": {"client_id": "omnigent-cli"}, "jti": "j1"},
            {"scope": "sessions", "grant_id": "g1"},
            {"some_later_claim": True},
        ):
            assert server.me(due | claims)[1] is None, claims
        # Accepted, so the claim alone is what stopped it.
        assert server.me(due | {"actor": "runner"})[0] == 200


def test_password_change_ends_a_renewed_session(db_uri: str, tmp_path: Path) -> None:
    with _serve(db_uri, tmp_path) as server:
        _, renewed = server.me(server.session(age=5 * _HOUR, left=3 * _HOUR))
        assert renewed is not None
        changed = server.browser.post(
            "/auth/users/me/password",
            json={"old_password": _PASSWORD, "new_password": _NEW_PASSWORD},
            headers={"Origin": _ORIGIN},
        )
        assert changed.is_success, changed.text
        assert server.me(renewed) == (401, None)


def test_oidc_session_renews(db_uri: str, tmp_path: Path) -> None:
    with _serve(db_uri, tmp_path, "oidc") as server:
        old = server.session(age=5 * _HOUR, left=3 * _HOUR, provider="github")
        status, renewed = server.me(old)
        assert status == 200
        assert _lasts(renewed, _TTL_HOURS * _HOUR)
        assert (renewed["iat"], renewed["provider"]) == (old["iat"], "github")
        # A ticket ties one sign-in to one CLI login; the renewed session drops it.
        _, renewed = server.me(old | {"cli_login_ticket": "t1"})
        assert renewed is not None
        assert "cli_login_ticket" not in renewed
