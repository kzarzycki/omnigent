"""Passkey login and the mobile sign-in handoff over real HTTP routes and real WebAuthn proofs.

Every assertion is signed by :class:`VirtualPasskey` and verified by the server's own
WebAuthn code; nothing between the route and the database is stubbed.
"""

from __future__ import annotations

import asyncio
import hashlib
import sys
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Any

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from omnigent.server import mobile_handoff, webauthn_service
from omnigent.server.accounts_store import SqlAlchemyAccountStore
from omnigent.server.android_asset_links import (
    ASSET_LINKS_SHA256_ENV,
    android_apk_key_hash_origins,
)
from omnigent.server.approval_broker import ApprovalBroker
from omnigent.server.passwords import hash_password
from tests.server._reauth_test_helper import ENROL, reauth_proof
from tests.server._webauthn_test_helper import VirtualPasskey, b64u_encode
from tests.server.test_passkeys import _ORIGIN, _build_accounts_app

pytestmark = pytest.mark.asyncio

_PASSWORD = "correct-horse-battery-staple"  # pragma: allowlist secret
_FINGERPRINT = ":".join(["AB"] * 32)
_APK_ORIGIN = "android:apk-key-hash:" + b64u_encode(b"\xab" * 32)
_SESSION_COOKIE = "__Host-ap_session"
# The worked example of RFC 7636, Appendix B, so the server is checked against the standard.
_VERIFIER = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"  # pragma: allowlist secret
_CHALLENGE = "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"  # pragma: allowlist secret
_HANDOFF = {
    "mobile_handoff": True,
    "code_challenge": _CHALLENGE,
    "code_challenge_method": "S256",
}


@pytest.fixture(autouse=True)
def _allow_test_origin(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OMNIGENT_WS_ALLOWED_ORIGINS", _ORIGIN)


@dataclass
class _Login:
    """An accounts server where ``alice`` has a passkey, and a signed-out browser."""

    app: FastAPI
    broker: ApprovalBroker
    accounts: SqlAlchemyAccountStore
    passkey: VirtualPasskey
    browser: httpx.AsyncClient

    async def begin(self, username: str | None = None) -> dict[str, Any]:
        body = {} if username is None else {"username": username}
        resp = await self.browser.post("/auth/passkey/begin", json=body)
        assert resp.status_code == 200, resp.text
        return resp.json()

    async def finish(
        self,
        begun: dict[str, Any],
        *,
        passkey: VirtualPasskey | None = None,
        origin: str = _ORIGIN,
        edit: Callable[[dict[str, Any]], None] | None = None,
        **extra: object,
    ) -> httpx.Response:
        credential = (passkey or self.passkey).authenticate(begun["options"], origin=origin)
        if edit is not None:
            edit(credential)
        return await self.browser.post(
            "/auth/passkey/finish",
            json={"challenge_id": begun["challenge_id"], "credential": credential, **extra},
        )

    async def handoff_code(self) -> str:
        resp = await self.finish(await self.begin(), **_HANDOFF)
        assert resp.status_code == 200, resp.text
        return resp.json()["handoff_code"]

    def new_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app),
            base_url=_ORIGIN,
            headers={"Origin": _ORIGIN},
        )


async def _enrol(client: httpx.AsyncClient, *, origin: str = _ORIGIN) -> VirtualPasskey:
    proof = await reauth_proof(client, ENROL, password=_PASSWORD)
    begun = await client.post(
        "/v1/passkeys/enrol/begin", json={"name": "Phone", "reauth_proof": proof}
    )
    assert begun.status_code == 200, begun.text
    selection = begun.json()["options"]["authenticatorSelection"]
    assert selection["residentKey"] == "required"
    passkey = VirtualPasskey()
    finished = await client.post(
        "/v1/passkeys/enrol/finish",
        json={
            "challenge_id": begun.json()["challenge_id"],
            "credential": passkey.register(begun.json()["options"], origin=origin),
        },
    )
    assert finished.status_code == 200, finished.text
    return passkey


@pytest_asyncio.fixture
async def login(tmp_path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Login]:
    monkeypatch.delenv(ASSET_LINKS_SHA256_ENV, raising=False)
    app, broker, headers = _build_accounts_app(tmp_path)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url=_ORIGIN, headers=headers
    ) as signed_in:
        passkey = await _enrol(signed_in)
    accounts = SqlAlchemyAccountStore(f"sqlite:///{tmp_path / 'passkeys.db'}")
    async with httpx.AsyncClient(
        transport=transport, base_url=_ORIGIN, headers={"Origin": _ORIGIN}
    ) as browser:
        yield _Login(app, broker, accounts, passkey, browser)


async def _exchange(
    client: httpx.AsyncClient, code: str, code_verifier: str | None = _VERIFIER
) -> httpx.Response:
    body = {"code": code} | ({} if code_verifier is None else {"code_verifier": code_verifier})
    return await client.post("/auth/mobile-handoff/exchange", json=body)


async def _signed_in_as(client: httpx.AsyncClient) -> str | None:
    resp = await client.get("/auth/me")
    return resp.json()["id"] if resp.status_code == 200 else None


async def test_discoverable_login_signs_in_and_advances_the_sign_count(login: _Login) -> None:
    begun = await login.begin()
    assert not begun["options"].get("allowCredentials")
    assert begun["options"]["userVerification"] == "required"

    resp = await login.finish(begun)

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["user"] == {"id": "alice", "is_admin": True}
    # A browser never asks for refresh material, so it never gets any.
    assert "refresh_token" not in body
    assert login.browser.cookies.get(_SESSION_COOKIE) == body["token"]
    assert await _signed_in_as(login.browser) == "alice"
    [stored] = login.broker.store.list_passkeys("alice")
    assert stored.sign_count == login.passkey.sign_count
    assert stored.last_used_at is not None


async def test_username_first_login_offers_only_that_accounts_passkeys(login: _Login) -> None:
    begun = await login.begin("  Alice ")
    assert [c["id"] for c in begun["options"]["allowCredentials"]] == [
        login.passkey.credential_id_b64
    ]

    # A passkey that isn't discoverable returns no user handle; the username names the account.
    def drop_user_handle(credential: dict[str, Any]) -> None:
        credential["response"]["userHandle"] = None

    resp = await login.finish(begun, edit=drop_user_handle)
    assert resp.status_code == 200, resp.text
    assert await _signed_in_as(login.browser) == "alice"


async def test_begin_does_not_reveal_which_accounts_have_passkeys(login: _Login) -> None:
    login.accounts.create_user_with_password(
        "bob", password_hash=hash_password(_PASSWORD), is_admin=False
    )
    for name in ("bob", "nobody"):
        first, second = await login.begin(name), await login.begin(name)
        [offered] = first["options"]["allowCredentials"]
        assert set(offered) == {"id", "type", "transports"}
        # The same answer every time, as a real credential would give.
        assert second["options"]["allowCredentials"] == [offered]


async def test_cli_can_ask_for_refresh_material(login: _Login) -> None:
    resp = await login.finish(await login.begin(), issue_refresh=True)
    assert resp.status_code == 200, resp.text
    assert resp.json()["refresh_token"]


async def test_configured_android_app_origin_signs_in_and_enrols(
    login: _Login, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Unconfigured, the app's origin is as foreign as any other.
    refused = await login.finish(await login.begin(), origin=_APK_ORIGIN)
    assert refused.status_code == 401

    monkeypatch.setenv(ASSET_LINKS_SHA256_ENV, _FINGERPRINT)
    assert android_apk_key_hash_origins() == [_APK_ORIGIN]
    signed_in = await login.finish(await login.begin(), origin=_APK_ORIGIN)
    assert signed_in.status_code == 200, signed_in.text
    # The web origin keeps working beside it, and the app can enrol a passkey too.
    assert (await login.finish(await login.begin())).status_code == 200
    await _enrol(login.browser, origin=_APK_ORIGIN)


@pytest.mark.parametrize(
    "origin",
    [
        "https://evil.example",
        "https://omnigent.example.test:8443",
        "http://omnigent.example.test",
        "android:apk-key-hash:" + b64u_encode(b"\xcd" * 32),
        _APK_ORIGIN + "=",
    ],
)
async def test_forged_origin_is_refused(
    login: _Login, monkeypatch: pytest.MonkeyPatch, origin: str
) -> None:
    monkeypatch.setenv(ASSET_LINKS_SHA256_ENV, _FINGERPRINT)
    resp = await login.finish(await login.begin(), origin=origin)
    assert resp.status_code == 401
    assert _SESSION_COOKIE not in resp.cookies


def _tamper_signature(credential: dict[str, Any]) -> None:
    credential["response"]["signature"] = b64u_encode(b"\x30\x06\x02\x01\x01\x02\x01\x01")


def _other_user_handle(credential: dict[str, Any]) -> None:
    credential["response"]["userHandle"] = b64u_encode(b"mallory")


def _no_user_handle(credential: dict[str, Any]) -> None:
    del credential["response"]["userHandle"]


def _no_response(credential: dict[str, Any]) -> None:
    del credential["response"]


def _garbage_client_data(credential: dict[str, Any]) -> None:
    credential["response"]["clientDataJSON"] = "!!!"


def _garbage_authenticator_data(credential: dict[str, Any]) -> None:
    credential["response"]["authenticatorData"] = "AAAA"


@pytest.mark.parametrize(
    "edit",
    [
        _tamper_signature,
        _other_user_handle,
        _no_user_handle,
        _no_response,
        _garbage_client_data,
        _garbage_authenticator_data,
    ],
)
async def test_bad_assertion_is_a_plain_401(
    login: _Login, edit: Callable[[dict[str, Any]], None]
) -> None:
    resp = await login.finish(await login.begin(), edit=edit)
    assert resp.status_code == 401, resp.text
    assert resp.json() == {"error": "passkey sign-in failed"}
    assert await _signed_in_as(login.browser) is None


async def test_unknown_passkey_and_wrong_account_are_refused(login: _Login) -> None:
    stranger = VirtualPasskey()
    stranger.user_handle = login.passkey.user_handle
    assert (await login.finish(await login.begin(), passkey=stranger)).status_code == 401
    # alice's own passkey can't finish a login begun for someone else.
    assert (await login.finish(await login.begin("nobody"))).status_code == 401


async def test_challenge_is_single_use_and_expires(
    login: _Login, monkeypatch: pytest.MonkeyPatch
) -> None:
    begun = await login.begin()
    assert (await login.finish(begun)).status_code == 200
    assert (await login.finish(begun)).status_code == 401

    begun = await login.begin()
    later = time.monotonic() + webauthn_service._LOGIN_CHALLENGE_TTL_SECONDS
    monkeypatch.setattr(webauthn_service.time, "monotonic", lambda: later)
    assert (await login.finish(begun)).status_code == 401


async def test_pending_logins_are_capped_oldest_first(
    login: _Login, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(webauthn_service, "_MAX_PENDING_LOGINS", 2)
    oldest, *newer = [await login.begin() for _ in range(3)]
    assert (await login.finish(oldest)).status_code == 401
    for begun in newer:
        assert (await login.finish(begun)).status_code == 200


async def test_deleted_accounts_passkey_never_opens_its_successor(login: _Login) -> None:
    login.accounts.create_user_with_password(
        "root", password_hash=hash_password(_PASSWORD), is_admin=True
    )
    [stored] = login.broker.store.list_passkeys("alice")
    assert login.accounts.delete_user("alice") is True
    assert login.broker.store.list_passkeys("alice") == []
    # One left behind by a server that didn't remove them yet.
    login.broker.store.create_passkey(
        user_id="alice",
        credential_id_b64=stored.credential_id_b64,
        public_key=stored.public_key,
        sign_count=stored.sign_count,
        name=stored.name,
    )
    assert (await login.finish(await login.begin())).status_code == 401

    login.accounts.create_user_with_password(
        "alice", password_hash=hash_password(_PASSWORD), is_admin=False
    )
    assert (await login.finish(await login.begin())).status_code == 401
    assert await _signed_in_as(login.browser) is None


async def test_handoff_code_signs_in_the_webview_exactly_once(login: _Login) -> None:
    resp = await login.finish(await login.begin(), **_HANDOFF)
    assert resp.status_code == 200, resp.text
    # The browser tab gets a code and nothing that could act as the user.
    assert set(resp.json()) == {"handoff_code", "expires_in"}
    assert resp.json()["expires_in"] == 60
    assert resp.headers["cache-control"] == "no-store"
    assert "set-cookie" not in resp.headers
    assert await _signed_in_as(login.browser) is None

    code = resp.json()["handoff_code"]
    async with login.new_client() as webview:
        exchanged = await _exchange(webview, code)
        assert exchanged.status_code == 200, exchanged.text
        assert exchanged.json()["user"]["id"] == "alice"
        assert await _signed_in_as(webview) == "alice"
    async with login.new_client() as thief:
        replayed = await _exchange(thief, code)
        assert replayed.status_code == 401
        assert "set-cookie" not in replayed.headers
        assert await _signed_in_as(thief) is None


async def test_password_login_can_hand_off_too(login: _Login) -> None:
    credentials = {"username": "alice", "password": _PASSWORD}
    wrong = await login.browser.post(
        "/auth/login",
        json={
            **credentials,
            "password": "nope",  # pragma: allowlist secret
            **_HANDOFF,
        },
    )
    assert wrong.status_code == 401
    issued = await login.browser.post("/auth/login", json={**credentials, **_HANDOFF})
    assert set(issued.json()) == {"handoff_code", "expires_in"}
    exchanged = await _exchange(login.browser, issued.json()["handoff_code"])
    assert exchanged.status_code == 200
    assert await _signed_in_as(login.browser) == "alice"


@pytest.mark.parametrize(
    "pkce",
    [
        {},
        {"code_challenge_method": "S256"},
        {"code_challenge": _CHALLENGE},
        {"code_challenge": _CHALLENGE, "code_challenge_method": "plain"},
        {"code_challenge": _CHALLENGE, "code_challenge_method": "s256"},
        {"code_challenge": "", "code_challenge_method": "S256"},
        {"code_challenge": _CHALLENGE[:-1], "code_challenge_method": "S256"},
        {"code_challenge": _CHALLENGE + "=", "code_challenge_method": "S256"},
        {"code_challenge": _CHALLENGE + "\n", "code_challenge_method": "S256"},
        {"code_challenge": _CHALLENGE[:-1] + "+", "code_challenge_method": "S256"},
    ],
)
async def test_handoff_without_an_s256_challenge_is_refused(
    login: _Login, pkce: dict[str, str]
) -> None:
    begun = await login.begin()
    passkey = await login.finish(begun, mobile_handoff=True, **pkce)
    password = await login.browser.post(
        "/auth/login",
        json={"username": "alice", "password": _PASSWORD, "mobile_handoff": True, **pkce},
    )
    for refused in (passkey, password):
        assert refused.status_code == 400, refused.text
        assert set(refused.json()) == {"error"}
        assert "set-cookie" not in refused.headers
    assert await _signed_in_as(login.browser) is None
    # Refused before the credential was looked at: the same challenge still signs in.
    assert (await login.finish(begun, **_HANDOFF)).status_code == 200


@pytest.mark.parametrize(
    "code_verifier",
    [
        None,
        "",
        _CHALLENGE,
        _VERIFIER[:-1] + "l",
        _VERIFIER[:-1],
        _VERIFIER + "=",
        _VERIFIER[:-1] + "é",
        "a" * 129,
    ],
)
async def test_intercepted_code_is_useless_without_the_verifier(
    login: _Login, code_verifier: str | None
) -> None:
    code = await login.handoff_code()
    async with login.new_client() as thief:
        refused = await _exchange(thief, code, code_verifier)
        assert refused.status_code == 401, refused.text
        assert refused.json() == {"error": "sign-in code invalid or expired"}
        assert "set-cookie" not in refused.headers
        assert await _signed_in_as(thief) is None
    # One attempt per code: the thief gets no second guess, whatever it learns later.
    assert (await _exchange(login.browser, code)).status_code == 401


async def test_verifier_must_have_the_length_the_standard_asks_for(login: _Login) -> None:
    for length, status in ((42, 401), (43, 200), (128, 200), (129, 401)):
        verifier = "~" * length
        challenge = b64u_encode(hashlib.sha256(verifier.encode()).digest())
        issued = await login.finish(
            await login.begin(), **{**_HANDOFF, "code_challenge": challenge}
        )
        exchanged = await _exchange(login.browser, issued.json()["handoff_code"], verifier)
        assert exchanged.status_code == status, length


async def test_handoff_code_expires_after_a_minute(
    login: _Login, monkeypatch: pytest.MonkeyPatch
) -> None:
    fresh, stale = await login.handoff_code(), await login.handoff_code()
    issued_by = time.monotonic()
    monkeypatch.setattr(mobile_handoff.time, "monotonic", lambda: issued_by + 55)
    ok = await _exchange(login.browser, fresh)
    assert ok.status_code == 200
    monkeypatch.setattr(mobile_handoff.time, "monotonic", lambda: issued_by + 60)
    late = await _exchange(login.browser, stale)
    assert late.status_code == 401


async def test_handoff_code_dies_with_the_accounts_sessions(login: _Login) -> None:
    code = await login.handoff_code()
    login.accounts.update_password("alice", hash_password(_PASSWORD), revoke_sessions=True)
    resp = await _exchange(login.browser, code)
    assert resp.status_code == 401
    unknown = await _exchange(login.browser, "nope")
    assert unknown.status_code == 401
    assert unknown.json() == resp.json()


async def test_manifest_and_routes_follow_the_passkey_switch(login: _Login) -> None:
    async def advertised() -> bool:
        return (await login.browser.get("/.well-known/omnigent.json")).json()["passkey_login"]

    assert await advertised() is True
    # What OMNIGENT_APPROVAL_STEP_UP=oidc configures: no passkeys anywhere.
    login.broker.step_up.configure(oidc=False, passkeys=False)
    assert await advertised() is False
    assert (await login.browser.post("/auth/passkey/begin", json={})).status_code == 404


async def test_handoff_codes_survive_concurrent_issue_and_redeem() -> None:
    """Worker threads issue while the event loop redeems, as step-up and exchange do."""
    codes: mobile_handoff.MobileHandoffCodes[str] = mobile_handoff.MobileHandoffCodes()
    # Many live codes keep each pruning pass long enough to be interrupted.
    for _ in range(2000):
        codes.issue("alice", _CHALLENGE)

    def issue_and_redeem() -> None:
        for _ in range(200):
            code = codes.issue("alice", _CHALLENGE)
            assert codes.redeem(code, _VERIFIER) == "alice"

    async def issue_and_redeem_on_loop() -> None:
        for _ in range(200):
            code = codes.issue("alice", _CHALLENGE)
            assert codes.redeem(code, _VERIFIER) == "alice"
            await asyncio.sleep(0)

    interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    try:
        await asyncio.gather(
            issue_and_redeem_on_loop(),
            *(asyncio.to_thread(issue_and_redeem) for _ in range(4)),
        )
    finally:
        sys.setswitchinterval(interval)
