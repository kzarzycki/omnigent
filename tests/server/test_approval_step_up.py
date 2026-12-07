"""Approval broker step-up through the deployment's own sign-in (OIDC, password), beyond passkeys.

Covers the invariants of #2456: a privileged approval or passkey enrolment
always needs a fresh re-authentication; the session cookie alone never
approves; an OIDC re-authentication is bound to the user, the pending action
and its grant options, is fresh (``auth_time``), and is single-use; and the
minted Ed25519 grant is the same one a passkey approval mints.
"""

from __future__ import annotations

import asyncio
import functools
import json
import time
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from jwt.algorithms import RSAAlgorithm
from starlette.responses import Response as StarletteResponse

from omnigent.errors import OmnigentError
from omnigent.server.accounts_config import AccountsConfig
from omnigent.server.admin_list import AdminList
from omnigent.server.approval_broker import (
    STEP_UP_OIDC_PROOF_ID,
    STEP_UP_PASSWORD_PROOF_ID,
    ApprovalBroker,
)
from omnigent.server.approval_signing import GrantSigner
from omnigent.server.auth import UnifiedAuthProvider
from omnigent.server.oidc import OIDCConfig, mint_session_cookie
from omnigent.server.routes.approvals import create_approvals_router
from omnigent.server.routes.auth import create_auth_router
from omnigent.server.routes.passkeys import create_passkeys_router
from omnigent.server.step_up import (
    PASSKEYS_OFF_MESSAGE,
    STEP_UP_BROWSER_COOKIE,
    StepUpError,
    StepUpService,
    bind_browser,
    browser_secret_from,
    oidc_step_up_available,
    oidc_step_up_login_url,
    passkey_enrol_binding,
    passkeys_allowed,
    step_up_cookies_secure,
)
from omnigent.server.webauthn_service import WebAuthnService
from omnigent.stores.approval_store import SqlAlchemyApprovalStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests.server._webauthn_test_helper import VirtualPasskey
from tests.server.test_approval_broker import (
    _ORIGIN as _ACCOUNTS_ORIGIN,
)
from tests.server.test_approval_broker import (
    _PASSWORD,
    _build_gateway_app,
    _gateway_call,
    _install_ask_policy,
    _setup_gateway_session,
    _wait_for_pending,
)

_ISSUER = "https://sso.example.test"
_CLIENT_ID = "omni-oidc-client"
_COOKIE_SECRET = bytes.fromhex("cd" * 32)
_TOKEN_ENDPOINT = "https://sso.example.test/token"
_ORIGIN = "https://omnigent.example.test"
_RP_ID = "omnigent.example.test"
_ALICE = "alice@example.com"
_BOB = "bob@example.com"


@pytest.fixture(autouse=True)
def _allow_test_origin(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OMNIGENT_WS_ALLOWED_ORIGINS", _ACCOUNTS_ORIGIN)


# ── Password step-up (accounts) ─────────────────────────────────


@pytest.mark.asyncio
async def test_password_step_up_approves_without_a_passkey(tmp_path, monkeypatch) -> None:
    """With no passkey, the account password approves the card and mints a verifiable grant."""
    app, broker, backend, owner_headers, runner_headers = _build_gateway_app(tmp_path)
    _install_ask_policy(monkeypatch)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url=_ACCOUNTS_ORIGIN, headers=owner_headers
    ) as client:
        session_id = await _setup_gateway_session(client)
        call_task = asyncio.create_task(_gateway_call(client, session_id, headers=runner_headers))
        pending = await _wait_for_pending(client)
        req = pending[0]
        # No passkey enrolled: the card offers the account password instead of failing closed.
        assert req["step_up_methods"] == ["password"]
        backend.call_tool.assert_not_awaited()

        url = f"/v1/approvals/requests/{req['id']}/approve"
        # The ambient session cookie alone never approves.
        ambient = await client.post(url, json={"duration": "once", "scope": "session"})
        assert ambient.status_code == 403
        wrong = await client.post(
            url, json={"duration": "once", "scope": "session", "password": "not-the-password"}
        )
        assert wrong.status_code == 403
        assert broker.list_pending("alice"), "a refused approval must leave the card pending"

        ok = await client.post(
            url, json={"duration": "once", "scope": "session", "password": _PASSWORD}
        )
        assert ok.status_code == 200, ok.text
        grant = ok.json()["grant"]
        assert grant["passkey_id"] == STEP_UP_PASSWORD_PROOF_ID

        rpc = await call_task
        assert rpc.json()["result"]["content"][0]["text"] == "ticket-42-result"
        backend.call_tool.assert_awaited_once()

        stored = broker.store.get_grant(grant["id"], "alice")
        assert stored is not None
        # The same Ed25519 grant a passkey approval mints, verifiable offline.
        assert broker.signer.verify_grant(stored, now=broker.now())
        audit = (await client.get("/v1/approvals/audit")).json()["data"]
        approved = next(e for e in audit if e["event_type"] == "approved")
        assert approved["detail"]["step_up_method"] == "password"


@pytest.mark.asyncio
async def test_password_step_up_is_refused_to_the_runner_token(tmp_path, monkeypatch) -> None:
    """The agent's runner token cannot approve without the password, even with no passkey."""
    app, broker, _backend, owner_headers, runner_headers = _build_gateway_app(tmp_path)
    _install_ask_policy(monkeypatch)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url=_ACCOUNTS_ORIGIN, headers=owner_headers
    ) as client:
        session_id = await _setup_gateway_session(client)
        call_task = asyncio.create_task(_gateway_call(client, session_id, headers=runner_headers))
        req_id = (await _wait_for_pending(client))[0]["id"]
        async with httpx.AsyncClient(
            transport=transport, base_url=_ACCOUNTS_ORIGIN, headers=runner_headers
        ) as runner:
            for body in (
                {"duration": "until_revoked", "scope": "everywhere"},
                {"duration": "once", "scope": "session", "password": "guess"},
                {"duration": "once", "scope": "session", "step_up_id": "stepup_forged"},
            ):
                attempt = await runner.post(f"/v1/approvals/requests/{req_id}/approve", json=body)
                assert attempt.status_code == 403, body
        assert broker.list_live_grants("alice") == []
        await client.post(f"/v1/approvals/requests/{req_id}/deny")
        await call_task


# ── OIDC step-up ────────────────────────────────────────────────


class _Idp:
    """A fake IdP: an RSA key for id_tokens and the token-endpoint answer."""

    def __init__(self) -> None:
        self.private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        jwk = json.loads(RSAAlgorithm.to_jwk(self.private_key.public_key()))
        jwk["alg"] = "RS256"
        self.signing_key = jwt.PyJWK.from_dict(jwk)
        self.next_id_token = ""

    def issue(self, *, email: str, auth_time: int | None) -> None:
        now = int(time.time())
        claims: dict[str, object] = {
            "iss": _ISSUER,
            "aud": _CLIENT_ID,
            "iat": now,
            "exp": now + 300,
            "sub": f"sub-{email}",
            "email": email,
            "email_verified": True,
        }
        if auth_time is not None:
            claims["auth_time"] = auth_time
        self.next_id_token = jwt.encode(claims, self.private_key, algorithm="RS256")


def _oidc_config(**overrides: object) -> OIDCConfig:
    fields: dict[str, object] = {
        "issuer": _ISSUER,
        "client_id": _CLIENT_ID,
        "client_secret": "secret",
        "redirect_uri": "http://testserver/auth/callback",
        "cookie_secret": _COOKIE_SECRET,
        "scopes": "openid email profile",
        "session_ttl_hours": 8,
        "logout_redirect_uri": None,
        "allowed_domains": None,
        "provider_type": "oidc",
        "authorization_endpoint": f"{_ISSUER}/authorize",
        "token_endpoint": _TOKEN_ENDPOINT,
        "jwks_uri": f"{_ISSUER}/jwks",
        "userinfo_endpoint": None,
        "allow_invites": False,
        "skip_email_verification": False,
        "email_claim": "email",
    }
    fields.update(overrides)
    return OIDCConfig(**fields)  # type: ignore[arg-type]


class _OidcHarness:
    def __init__(self, client: TestClient, broker: ApprovalBroker, idp: _Idp, config: OIDCConfig):
        self.client = client
        self.broker = broker
        self.idp = idp
        self.config = config

    def sign_in(self, user: str) -> None:
        cookie = mint_session_cookie(user, _COOKIE_SECRET, 8, "oidc")
        # Drop the session cookie a callback may have set, so this user is the only one.
        self.client.cookies.delete(self.config.session_cookie_name)
        self.client.cookies.set(self.config.session_cookie_name, cookie)

    def park(
        self,
        target: str = "git push origin main",
        user: str = _ALICE,
        action_kind: str = "sudo",
    ):
        """Park an approval request on the app's loop; return its future and the request id."""
        before = {r.id for r in self.broker.list_pending(user)}
        future = self.client.portal.start_task_soon(
            functools.partial(
                self.broker.request_approval,
                user_id=user,
                action_kind=action_kind,
                target=target,
                session_id="conv_1",
                host_id="host_1",
                harness="claude",
                reason="needs root",
            )
        )
        for _ in range(200):
            new = [r.id for r in self.broker.list_pending(user) if r.id not in before]
            if new:
                return future, new[0]
            time.sleep(0.01)
        raise AssertionError("approval request never parked")

    def reauth(self, start_url: str, body: dict, *, email: str, auth_time: int | None):
        """Begin a step-up, run the IdP round-trip, and return (step_up_id, callback response)."""
        begin = self.client.post(start_url, json=body)
        assert begin.status_code == 200, begin.text
        step_up_id = begin.json()["step_up_id"]
        login = self.client.get(begin.json()["login_url"], follow_redirects=False)
        assert login.status_code == 302, login.text
        idp_params = parse_qs(urlsplit(login.headers["location"]).query)
        # The IdP is told to re-authenticate, not to reuse its session.
        assert idp_params["prompt"] == ["login"]
        assert "max_age" in idp_params
        state = idp_params["state"][0]
        self.idp.issue(email=email, auth_time=auth_time)
        callback = self.client.get(
            f"/auth/callback?code=auth-code&state={state}", follow_redirects=False
        )
        return step_up_id, callback


@pytest.fixture
def oidc(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[_OidcHarness]:
    """An OIDC server; indirect param ``False`` turns passkeys off (SSO-only step-up).

    A dict param also takes ``require_reauth`` (``OMNIGENT_OIDC_REQUIRE_REAUTH``).
    """
    param = getattr(request, "param", True)
    options = param if isinstance(param, dict) else {"passkeys": param}
    config = _oidc_config(require_reauth=options.get("require_reauth", True))
    yield from _build_oidc(tmp_path, monkeypatch, config, passkeys=options.get("passkeys", True))


# Runs a scenario with passkeys on (the default) and with OMNIGENT_APPROVAL_STEP_UP=oidc.
_WITH_AND_WITHOUT_PASSKEYS = pytest.mark.parametrize(
    "oidc", [True, False], ids=["passkeys", "sso-only"], indirect=True
)
_SSO_ONLY = pytest.mark.parametrize("oidc", [False], ids=["sso-only"], indirect=True)
# The step-up checks auth_time itself, even where OMNIGENT_OIDC_REQUIRE_REAUTH=0 relaxes sign-in.
_AUTH_TIME_CASES = pytest.mark.parametrize(
    "oidc",
    [True, False, {"passkeys": False, "require_reauth": False}],
    ids=["passkeys", "sso-only", "sso-only-reauth-unchecked"],
    indirect=True,
)


@pytest.fixture
def oidc_https(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[_OidcHarness]:
    """An HTTPS-configured server reached over plain HTTP, like one behind a TLS proxy."""
    config = _oidc_config(redirect_uri="https://testserver/auth/callback")
    yield from _build_oidc(tmp_path, monkeypatch, config)


def _build_oidc(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: OIDCConfig,
    *,
    passkeys: bool = True,
) -> Iterator[_OidcHarness]:
    db_uri = f"sqlite:///{tmp_path / 'stepup.db'}"
    idp = _Idp()
    provider = UnifiedAuthProvider(source="oidc", oidc_config=config)
    broker = ApprovalBroker(
        SqlAlchemyApprovalStore(db_uri),
        GrantSigner(),
        WebAuthnService(origin=_ORIGIN, rp_id=_RP_ID),
        default_timeout_seconds=30.0,
    )
    broker.configure_step_up(oidc=oidc_step_up_available(provider), passkeys=passkeys)

    original_post = httpx.AsyncClient.post

    async def _post(self: httpx.AsyncClient, url: object, *args: object, **kwargs: object):
        if str(url) == _TOKEN_ENDPOINT:
            return httpx.Response(200, json={"id_token": idp.next_id_token})
        return await original_post(self, url, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(httpx.AsyncClient, "post", _post)
    monkeypatch.setattr(jwt.PyJWKClient, "get_signing_key_from_jwt", lambda s, t: idp.signing_key)

    admins = tmp_path / "admins"
    admins.write_text("")
    app = FastAPI()

    @app.exception_handler(OmnigentError)
    async def _omnigent_error(_request: Request, exc: OmnigentError) -> JSONResponse:
        return JSONResponse(status_code=exc.http_status, content={"error": str(exc)})

    app.state.approval_broker = broker
    app.include_router(
        create_auth_router(provider, SqlAlchemyPermissionStore(db_uri), AdminList(admins)),
        prefix="/auth",
    )
    app.include_router(
        create_approvals_router(broker, enabled=lambda: True, auth_provider=provider),
        prefix="/v1",
    )
    app.include_router(
        create_passkeys_router(broker, enabled=lambda: True, auth_provider=provider),
        prefix="/v1",
    )
    with TestClient(app, headers={"Origin": _ORIGIN}) as client:
        harness = _OidcHarness(client, broker, idp, config)
        harness.sign_in(_ALICE)
        yield harness


_ONCE = {"duration": "once", "scope": "session"}


@_WITH_AND_WITHOUT_PASSKEYS
def test_oidc_step_up_approves_and_mints_a_grant(oidc: _OidcHarness) -> None:
    """A fresh OIDC re-auth of the card's owner approves it and mints a verifiable grant."""
    future, req_id = oidc.park()
    listed = oidc.client.get("/v1/approvals/requests").json()["data"]
    assert listed[0]["step_up_methods"] == ["oidc"]

    # The ambient session cookie alone is refused.
    ambient = oidc.client.post(f"/v1/approvals/requests/{req_id}/approve", json=_ONCE)
    assert ambient.status_code == 403

    step_up_id, callback = oidc.reauth(
        f"/v1/approvals/requests/{req_id}/step-up/oidc",
        {**_ONCE, "return_to": "/inbox"},
        email=_ALICE,
        auth_time=int(time.time()),
    )
    assert callback.status_code == 302, callback.text
    back = urlsplit(callback.headers["location"])
    assert back.path == "/inbox"
    assert parse_qs(back.query)["step_up"] == [step_up_id]

    approved = oidc.client.post(
        f"/v1/approvals/requests/{req_id}/approve", json={**_ONCE, "step_up_id": step_up_id}
    )
    assert approved.status_code == 200, approved.text
    grant = approved.json()["grant"]
    assert grant["passkey_id"] == STEP_UP_OIDC_PROOF_ID
    decision = future.result(timeout=5)
    assert decision.approved and decision.status == "approved"
    stored = oidc.broker.store.get_grant(grant["id"], _ALICE)
    assert stored is not None
    assert oidc.broker.signer.verify_grant(stored, now=oidc.broker.now())
    claims = jwt.decode(
        grant["signed_token"],
        oidc.broker.signer.public_pem(),
        algorithms=["EdDSA"],
        options={"verify_aud": False},
    )
    assert claims["sub"] == _ALICE
    assert claims["act"] == "sudo"
    assert claims["tgt"] == "git push origin main"

    # Single use: the consumed step-up cannot approve another card.
    future2, req2 = oidc.park(target="git push origin dev")
    replay = oidc.client.post(
        f"/v1/approvals/requests/{req2}/approve", json={**_ONCE, "step_up_id": step_up_id}
    )
    assert replay.status_code == 403
    oidc.client.post(f"/v1/approvals/requests/{req2}/deny")
    assert future2.result(timeout=5).status == "denied"


@_AUTH_TIME_CASES
def test_oidc_step_up_rejects_stale_auth_time(oidc: _OidcHarness) -> None:
    """An id_token whose auth_time predates the demand (IdP reused its session) is refused."""
    future, req_id = oidc.park()
    step_up_id, callback = oidc.reauth(
        f"/v1/approvals/requests/{req_id}/step-up/oidc",
        _ONCE,
        email=_ALICE,
        auth_time=int(time.time()) - 600,
    )
    assert callback.status_code == 403
    attempt = oidc.client.post(
        f"/v1/approvals/requests/{req_id}/approve", json={**_ONCE, "step_up_id": step_up_id}
    )
    assert attempt.status_code == 403
    assert oidc.broker.store.list_live_grants(_ALICE, now=oidc.broker.now()) == []
    oidc.client.post(f"/v1/approvals/requests/{req_id}/deny")
    future.result(timeout=5)


@_AUTH_TIME_CASES
def test_oidc_step_up_rejects_missing_auth_time(oidc: _OidcHarness) -> None:
    """Without auth_time, fresh re-authentication is unproven, so the step-up fails closed."""
    future, req_id = oidc.park()
    step_up_id, callback = oidc.reauth(
        f"/v1/approvals/requests/{req_id}/step-up/oidc", _ONCE, email=_ALICE, auth_time=None
    )
    assert callback.status_code == 403
    attempt = oidc.client.post(
        f"/v1/approvals/requests/{req_id}/approve", json={**_ONCE, "step_up_id": step_up_id}
    )
    assert attempt.status_code == 403
    oidc.client.post(f"/v1/approvals/requests/{req_id}/deny")
    future.result(timeout=5)


def test_oidc_step_up_rejects_a_different_user(oidc: _OidcHarness) -> None:
    """Signing in at the IdP as someone else neither satisfies the step-up nor logs them in."""
    future, req_id = oidc.park()
    step_up_id, callback = oidc.reauth(
        f"/v1/approvals/requests/{req_id}/step-up/oidc",
        _ONCE,
        email=_BOB,
        auth_time=int(time.time()),
    )
    assert callback.status_code == 403
    assert oidc.config.session_cookie_name not in callback.headers.get("set-cookie", "")
    attempt = oidc.client.post(
        f"/v1/approvals/requests/{req_id}/approve", json={**_ONCE, "step_up_id": step_up_id}
    )
    assert attempt.status_code == 403
    oidc.client.post(f"/v1/approvals/requests/{req_id}/deny")
    future.result(timeout=5)


def test_oidc_step_up_is_bound_to_the_card_and_options(oidc: _OidcHarness) -> None:
    """A step-up for once/session cannot approve wider options nor be replayed via the callback."""
    # An MCP tool card: sudo cards refuse "everywhere" before any proof is checked.
    future, req_id = oidc.park(target="tracker__delete_ticket", action_kind="mcp_tool")
    step_up_id, callback = oidc.reauth(
        f"/v1/approvals/requests/{req_id}/step-up/oidc",
        _ONCE,
        email=_ALICE,
        auth_time=int(time.time()),
    )
    assert callback.status_code == 302
    wider = oidc.client.post(
        f"/v1/approvals/requests/{req_id}/approve",
        json={"duration": "until_revoked", "scope": "everywhere", "step_up_id": step_up_id},
    )
    assert wider.status_code == 403

    # Replaying the same state through the callback cannot re-verify the ticket.
    with pytest.raises(StepUpError):
        oidc.broker.step_up.record_oidc_reauth(
            step_up_id,
            identity=_ALICE,
            auth_time=int(time.time()),
            browser_secret=oidc.client.cookies.get(STEP_UP_BROWSER_COOKIE),
        )

    # Bob, signed in, cannot use Alice's verified step-up (nor see her card).
    oidc.sign_in(_BOB)
    stolen = oidc.client.post(
        f"/v1/approvals/requests/{req_id}/approve", json={**_ONCE, "step_up_id": step_up_id}
    )
    assert stolen.status_code in (403, 404)
    oidc.sign_in(_ALICE)
    ok = oidc.client.post(
        f"/v1/approvals/requests/{req_id}/approve", json={**_ONCE, "step_up_id": step_up_id}
    )
    assert ok.status_code == 200, ok.text
    assert future.result(timeout=5).approved


def test_oidc_step_up_enrols_passkeys_on_a_passwordless_account(oidc: _OidcHarness) -> None:
    """An OIDC-only account (no password) enrols a first and a second passkey via fresh re-auth."""
    listed = oidc.client.get("/v1/passkeys").json()
    assert listed["data"] == []
    assert listed["oidc_step_up_allowed"] is True
    assert listed["additional_password_allowed"] is False

    # No proof at all: refused.
    assert oidc.client.post("/v1/passkeys/enrol/begin", json={"name": "Phone"}).status_code == 403

    enrolled = []
    for name in ("Phone", "Laptop"):
        step_up_id, callback = oidc.reauth(
            "/v1/passkeys/enrol/step-up/oidc",
            {"return_to": "/settings/passkeys"},
            email=_ALICE,
            auth_time=int(time.time()),
        )
        assert callback.status_code == 302, callback.text
        begin = oidc.client.post(
            "/v1/passkeys/enrol/begin", json={"name": name, "step_up_id": step_up_id}
        )
        assert begin.status_code == 200, begin.text
        passkey = VirtualPasskey(name=name)
        finish = oidc.client.post(
            "/v1/passkeys/enrol/finish",
            json={
                "challenge_id": begin.json()["challenge_id"],
                "credential": passkey.register(begin.json()["options"], origin=_ORIGIN),
            },
        )
        assert finish.status_code == 200, finish.text
        enrolled.append(passkey)

        # Single use: the same step-up cannot start another enrolment.
        replay = oidc.client.post(
            "/v1/passkeys/enrol/begin", json={"name": "Extra", "step_up_id": step_up_id}
        )
        assert replay.status_code == 403

    assert len(oidc.client.get("/v1/passkeys").json()["data"]) == 2

    # Ambient cookie alone still cannot add a third.
    assert oidc.client.post("/v1/passkeys/enrol/begin", json={"name": "Third"}).status_code == 403

    # With a passkey enrolled, it becomes the fastest approval method, and still works.
    future, req_id = oidc.park()
    assert oidc.client.get("/v1/approvals/requests").json()["data"][0]["step_up_methods"] == [
        "passkey",
        "oidc",
    ]
    challenge = oidc.client.post(f"/v1/approvals/requests/{req_id}/challenge", json=_ONCE)
    assert challenge.status_code == 200, challenge.text
    assertion = enrolled[1].authenticate(challenge.json()["options"], origin=_ORIGIN)
    approved = oidc.client.post(
        f"/v1/approvals/requests/{req_id}/approve",
        json={**_ONCE, "challenge_id": challenge.json()["challenge_id"], "credential": assertion},
    )
    assert approved.status_code == 200, approved.text
    assert future.result(timeout=5).approved


def test_approval_step_up_cannot_enrol_a_passkey(oidc: _OidcHarness) -> None:
    """A step-up issued for an approval card is refused for passkey enrolment (purpose binding)."""
    future, req_id = oidc.park()
    step_up_id, callback = oidc.reauth(
        f"/v1/approvals/requests/{req_id}/step-up/oidc",
        _ONCE,
        email=_ALICE,
        auth_time=int(time.time()),
    )
    assert callback.status_code == 302
    attempt = oidc.client.post(
        "/v1/passkeys/enrol/begin", json={"name": "Phone", "step_up_id": step_up_id}
    )
    assert attempt.status_code == 403
    oidc.client.post(f"/v1/approvals/requests/{req_id}/deny")
    future.result(timeout=5)


def _seed_passkey(broker: ApprovalBroker, user: str) -> VirtualPasskey:
    """Store a passkey for *user* through the WebAuthn service, bypassing the enrolment routes."""
    passkey = VirtualPasskey(name="Phone")
    challenge_id, options = broker.webauthn.begin_registration(
        user_id=user, name=passkey.name, existing_passkeys=[], origin=_ORIGIN, rp_id=_RP_ID
    )
    verified, name = broker.webauthn.finish_registration(
        challenge_id=challenge_id,
        user_id=user,
        credential=passkey.register(options, origin=_ORIGIN),
    )
    broker.store.create_passkey(
        user_id=user,
        credential_id_b64=verified.credential_id_b64,
        public_key=verified.public_key,
        sign_count=verified.sign_count,
        name=name,
        now=broker.now(),
    )
    return passkey


@_SSO_ONLY
def test_sso_only_server_refuses_every_passkey_path(oidc: _OidcHarness) -> None:
    """With OMNIGENT_APPROVAL_STEP_UP=oidc an enrolled passkey neither approves nor enrols."""
    passkey = _seed_passkey(oidc.broker, _ALICE)
    future, req_id = oidc.park()
    assert oidc.client.get("/v1/approvals/requests").json()["data"][0]["step_up_methods"] == [
        "oidc"
    ]

    challenge = oidc.client.post(f"/v1/approvals/requests/{req_id}/challenge", json=_ONCE)
    assert challenge.status_code == 403
    assert challenge.json()["detail"] == PASSKEYS_OFF_MESSAGE

    # A genuine card-bound assertion (its challenge minted on the broker) still cannot approve.
    minted = oidc.broker.begin_approve_challenge(
        request_id=req_id, user_id=_ALICE, origin=_ORIGIN, rp_id=_RP_ID
    )
    by_passkey = oidc.client.post(
        f"/v1/approvals/requests/{req_id}/approve",
        json={
            **_ONCE,
            "challenge_id": minted["challenge_id"],
            "credential": passkey.authenticate(minted["options"], origin=_ORIGIN),
        },
    )
    assert by_passkey.status_code == 403
    assert by_passkey.json()["detail"] == PASSKEYS_OFF_MESSAGE
    assert oidc.broker.store.list_live_grants(_ALICE, now=oidc.broker.now()) == []

    # Enrolment: no step-up, no proof challenge, no finish, even for a valid registration.
    for path in ("/v1/passkeys/enrol/step-up/oidc", "/v1/passkeys/enrol/proof-challenge"):
        refused = oidc.client.post(path, json={})
        assert refused.status_code == 403, path
        assert refused.json()["detail"] == PASSKEYS_OFF_MESSAGE
    second = VirtualPasskey(name="Laptop")
    registration_id, options = oidc.broker.webauthn.begin_registration(
        user_id=_ALICE, name=second.name, existing_passkeys=[], origin=_ORIGIN, rp_id=_RP_ID
    )
    finish = oidc.client.post(
        "/v1/passkeys/enrol/finish",
        json={
            "challenge_id": registration_id,
            "credential": second.register(options, origin=_ORIGIN),
        },
    )
    assert finish.status_code == 403
    assert oidc.broker.store.count_passkeys(_ALICE) == 1

    # An admin enrolment code is refused before it is redeemed.
    oidc.sign_in(_BOB)
    code, _expires = oidc.broker.store.create_enrolment_code(_BOB)
    begin = oidc.client.post(
        "/v1/passkeys/enrol/begin", json={"name": "Key", "enrolment_code": code}
    )
    assert begin.status_code == 403
    assert begin.json()["detail"] == PASSKEYS_OFF_MESSAGE
    assert oidc.broker.store.redeem_enrolment_code(_BOB, code) is True

    # The SSO step-up still approves the card.
    oidc.sign_in(_ALICE)
    step_up_id, callback = oidc.reauth(
        f"/v1/approvals/requests/{req_id}/step-up/oidc",
        _ONCE,
        email=_ALICE,
        auth_time=int(time.time()),
    )
    assert callback.status_code == 302, callback.text
    approved = oidc.client.post(
        f"/v1/approvals/requests/{req_id}/approve", json={**_ONCE, "step_up_id": step_up_id}
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["grant"]["passkey_id"] == STEP_UP_OIDC_PROOF_ID
    assert future.result(timeout=5).approved


@pytest.mark.parametrize(
    ("raw", "allowed"),
    [(None, True), ("", True), ("  ", True), ("oidc", False), (" OIDC ", False)],
)
def test_passkeys_allowed_reads_the_approval_step_up_setting(
    raw: str | None, allowed: bool
) -> None:
    environ = {} if raw is None else {"OMNIGENT_APPROVAL_STEP_UP": raw}
    assert passkeys_allowed(environ) is allowed


def test_passkeys_allowed_refuses_an_unknown_value() -> None:
    """A typo fails at startup rather than silently leaving passkeys on."""
    with pytest.raises(RuntimeError, match="OMNIGENT_APPROVAL_STEP_UP"):
        passkeys_allowed({"OMNIGENT_APPROVAL_STEP_UP": "odic"})


def test_osudo_submit_parks_for_an_oidc_user_without_a_passkey(oidc: _OidcHarness) -> None:
    """The osudo long-poll path offers SSO step-up instead of failing closed with no passkey."""
    pending, decision = oidc.client.portal.call(
        functools.partial(
            oidc.broker.submit_request,
            user_id=_ALICE,
            action_kind="sudo",
            target="/usr/bin/systemctl status nginx",
            session_id=None,
            host_id="host_1",
            harness=None,
            reason="sudo",
            unattributed=True,
        )
    )
    assert decision is None
    assert pending is not None
    listed = oidc.client.get("/v1/approvals/requests").json()["data"]
    assert [r["id"] for r in listed] == [pending.id]
    assert listed[0]["step_up_methods"] == ["oidc"]
    oidc.client.post(f"/v1/approvals/requests/{pending.id}/deny")


def _second_client(oidc: _OidcHarness, **headers: str) -> TestClient:
    return TestClient(oidc.client.app, headers={"Origin": _ORIGIN, **headers})


def test_runner_token_cannot_enrol_a_passkey_via_step_up(oidc: _OidcHarness) -> None:
    """Exploit 1A: the agent's runner token can neither start nor redeem an enrolment step-up."""
    provider = UnifiedAuthProvider(source="oidc", oidc_config=oidc.config)
    runner_token = provider.mint_runner_token(_ALICE, ttl_seconds=600)
    assert runner_token is not None
    with _second_client(oidc, Authorization=f"Bearer {runner_token}") as agent:
        started = agent.post("/v1/passkeys/enrol/step-up/oidc", json={"return_to": "/"})
        assert started.status_code == 403, started.text

        # The owner completes a real step-up in their browser; the agent still cannot use it.
        step_up_id, callback = oidc.reauth(
            "/v1/passkeys/enrol/step-up/oidc",
            {"return_to": "/settings/passkeys"},
            email=_ALICE,
            auth_time=int(time.time()),
        )
        assert callback.status_code == 302
        for path, body in (
            ("/v1/passkeys/enrol/begin", {"name": "Rogue", "step_up_id": step_up_id}),
            ("/v1/passkeys/enrol/proof-challenge", {}),
            ("/v1/passkeys/enrol/finish", {"challenge_id": "x", "credential": {"id": "x"}}),
        ):
            attempt = agent.post(path, json=body)
            assert attempt.status_code == 403, (path, attempt.text)
    assert oidc.broker.store.list_passkeys(_ALICE) == []
    # The step-up is still the owner's to use, in the browser that started it.
    begin = oidc.client.post(
        "/v1/passkeys/enrol/begin", json={"name": "Phone", "step_up_id": step_up_id}
    )
    assert begin.status_code == 200, begin.text


def test_runner_token_cannot_start_or_redeem_an_approval_step_up(oidc: _OidcHarness) -> None:
    """Exploit 1B: the runner token cannot start a wildcard step-up nor approve with one."""
    future, req_id = oidc.park(target="tracker__delete_ticket", action_kind="mcp_tool")
    provider = UnifiedAuthProvider(source="oidc", oidc_config=oidc.config)
    runner_token = provider.mint_runner_token(_ALICE, ttl_seconds=600)
    assert runner_token is not None
    wide = {"duration": "until_revoked", "scope": "everywhere", "target_pattern": "*"}
    with _second_client(oidc, Authorization=f"Bearer {runner_token}") as agent:
        started = agent.post(
            f"/v1/approvals/requests/{req_id}/step-up/oidc", json={**wide, "return_to": "/"}
        )
        assert started.status_code == 403, started.text
        step_up_id, callback = oidc.reauth(
            f"/v1/approvals/requests/{req_id}/step-up/oidc",
            wide,
            email=_ALICE,
            auth_time=int(time.time()),
        )
        assert callback.status_code == 302
        for path, body in (
            (f"/v1/approvals/requests/{req_id}/approve", {**wide, "step_up_id": step_up_id}),
            (f"/v1/approvals/requests/{req_id}/challenge", _ONCE),
        ):
            attempt = agent.post(path, json=body)
            assert attempt.status_code == 403, (path, attempt.text)
    assert oidc.broker.store.list_live_grants(_ALICE, now=oidc.broker.now()) == []
    oidc.client.post(f"/v1/approvals/requests/{req_id}/deny")
    assert future.result(timeout=5).status == "denied"


def test_step_up_is_bound_to_the_browser_that_started_it(oidc: _OidcHarness) -> None:
    """Another browser (even Alice's own) can neither sign in for nor redeem someone's step-up."""
    future, req_id = oidc.park(target="tracker__delete_ticket", action_kind="mcp_tool")
    alice_cookie = oidc.client.cookies.get(oidc.config.session_cookie_name)
    assert alice_cookie is not None
    with _second_client(oidc) as other:
        other.cookies.set(oidc.config.session_cookie_name, alice_cookie)
        # A step-up started in the other client: the owner's browser cannot sign in for it.
        started = other.post(
            f"/v1/approvals/requests/{req_id}/step-up/oidc", json={**_ONCE, "return_to": "/"}
        )
        assert started.status_code == 200, started.text
        lured = oidc.client.get(started.json()["login_url"], follow_redirects=False)
        assert lured.status_code == 403

        # A step-up the owner's browser verified: the other client cannot redeem it.
        step_up_id, callback = oidc.reauth(
            f"/v1/approvals/requests/{req_id}/step-up/oidc",
            _ONCE,
            email=_ALICE,
            auth_time=int(time.time()),
        )
        assert callback.status_code == 302
        stolen = other.post(
            f"/v1/approvals/requests/{req_id}/approve", json={**_ONCE, "step_up_id": step_up_id}
        )
        assert stolen.status_code == 403
    ok = oidc.client.post(
        f"/v1/approvals/requests/{req_id}/approve", json={**_ONCE, "step_up_id": step_up_id}
    )
    assert ok.status_code == 200, ok.text
    assert future.result(timeout=5).approved


def test_oidc_step_up_tolerates_a_small_idp_clock_lag(oidc: _OidcHarness) -> None:
    """An auth_time 2 s behind our clock (IdP clock skew) is still a fresh re-authentication."""
    step_up_id, callback = oidc.reauth(
        "/v1/passkeys/enrol/step-up/oidc",
        {"return_to": "/settings/passkeys"},
        email=_ALICE,
        auth_time=int(time.time()) - 2,
    )
    assert callback.status_code == 302, callback.text
    begin = oidc.client.post(
        "/v1/passkeys/enrol/begin", json={"name": "Phone", "step_up_id": step_up_id}
    )
    assert begin.status_code == 200, begin.text


# ── Units ───────────────────────────────────────────────────────


def test_oidc_step_up_availability() -> None:
    """GitHub OAuth and prompt-less IdPs cannot force re-auth, so they offer no OIDC step-up."""
    assert oidc_step_up_available(UnifiedAuthProvider(source="oidc", oidc_config=_oidc_config()))
    assert not oidc_step_up_available(
        UnifiedAuthProvider(source="oidc", oidc_config=_oidc_config(provider_type="github"))
    )
    assert not oidc_step_up_available(
        UnifiedAuthProvider(
            source="oidc", oidc_config=_oidc_config(reauth_prompt=False, require_reauth=False)
        )
    )
    assert not oidc_step_up_available(None)


def test_step_up_ticket_expires() -> None:
    """A ticket past its TTL can neither be verified nor consumed."""
    service = StepUpService(ttl_seconds=0)
    binding = passkey_enrol_binding(_ALICE)
    ticket = service.begin(
        user_id=_ALICE, purpose="passkey_enrol", binding=binding, browser_secret="b"
    )
    with pytest.raises(StepUpError):
        service.record_oidc_reauth(
            ticket.id, identity=_ALICE, auth_time=int(time.time()), browser_secret="b"
        )
    with pytest.raises(StepUpError):
        service.consume(
            ticket.id,
            user_id=_ALICE,
            purpose="passkey_enrol",
            binding=binding,
            browser_secret="b",
        )


def test_step_up_ticket_needs_an_auth_time() -> None:
    """A ticket is never verified without auth_time, whatever its caller checked first."""
    service = StepUpService()
    binding = passkey_enrol_binding(_ALICE)
    ticket = service.begin(
        user_id=_ALICE, purpose="passkey_enrol", binding=binding, browser_secret="b"
    )
    with pytest.raises(StepUpError, match="did not report when"):
        service.record_oidc_reauth(ticket.id, identity=_ALICE, auth_time=None, browser_secret="b")
    with pytest.raises(StepUpError, match="has not completed"):
        service.consume(
            ticket.id,
            user_id=_ALICE,
            purpose="passkey_enrol",
            binding=binding,
            browser_secret="b",
        )


def test_step_up_login_url_keeps_return_path() -> None:
    """The login URL forces re-auth and brings the browser back with the step-up id."""
    url = oidc_step_up_login_url(base_path="/omni", ticket_id="stepup_x", return_to="/inbox?a=1")
    parts = urlsplit(url)
    assert parts.path == "/omni/auth/login"
    query = parse_qs(parts.query)
    assert query["reauth"] == ["1"]
    assert query["step_up"] == ["stepup_x"]
    assert query["return_to"] == ["/inbox?a=1&step_up=stepup_x"]
    fallback = parse_qs(
        urlsplit(
            oidc_step_up_login_url(base_path="", ticket_id="t", return_to="https://evil")
        ).query
    )
    assert fallback["return_to"] == ["/?step_up=t"]


# ── Step-up browser cookie hardening ────────────────────────────


class _FakeRequest:
    def __init__(self, scheme: str = "http", cookies: dict[str, str] | None = None) -> None:
        self.url = SimpleNamespace(scheme=scheme)
        self.cookies = cookies or {}


def _bound_cookie(request: _FakeRequest, **kwargs: object) -> tuple[str, str]:
    response = StarletteResponse()
    secret = bind_browser(request, response, **kwargs)  # type: ignore[arg-type]
    return secret, response.headers["set-cookie"]


def test_step_up_cookie_is_host_prefixed_and_secure_over_https() -> None:
    """An HTTPS config gets ``__Host-`` + Secure though a TLS proxy makes the request look http."""
    secret, header = _bound_cookie(_FakeRequest(scheme="http"), secure=True)
    assert header.startswith(f"__Host-omnigent_step_up_browser={secret};")
    assert "Secure" in header and "HttpOnly" in header and "Path=/" in header
    assert "Domain" not in header


def test_step_up_cookie_stays_plain_over_http() -> None:
    """Local HTTP keeps the unprefixed, non-Secure cookie (browsers drop ``__Host-`` there)."""
    _secret, header = _bound_cookie(_FakeRequest(), secure=False)
    assert header.startswith("omnigent_step_up_browser=")
    assert "Secure" not in header and "__Host-" not in header


def test_step_up_cookie_without_config_falls_back_to_request_scheme() -> None:
    assert "Secure" in _bound_cookie(_FakeRequest(scheme="https"))[1]
    assert "Secure" not in _bound_cookie(_FakeRequest(scheme="http"))[1]


def test_step_up_browser_secret_reads_either_cookie_name() -> None:
    assert (
        browser_secret_from(_FakeRequest(cookies={"__Host-omnigent_step_up_browser": "a"})) == "a"
    )
    assert browser_secret_from(_FakeRequest(cookies={STEP_UP_BROWSER_COOKIE: "b"})) == "b"
    assert browser_secret_from(_FakeRequest()) is None
    # A returning browser keeps its secret.
    secret, _ = _bound_cookie(
        _FakeRequest(cookies={"__Host-omnigent_step_up_browser": "a"}), secure=True
    )
    assert secret == "a"


def test_step_up_cookies_secure_follows_the_auth_config() -> None:
    https = UnifiedAuthProvider(
        source="oidc", oidc_config=_oidc_config(redirect_uri="https://x.test/auth/callback")
    )
    http = UnifiedAuthProvider(source="oidc", oidc_config=_oidc_config())
    assert step_up_cookies_secure(https) is True
    assert step_up_cookies_secure(http) is False
    assert step_up_cookies_secure(None) is None


_HOST_COOKIE = "__Host-omnigent_step_up_browser"


def _assert_host_cookie(response: httpx.Response) -> str:
    """Assert the response set the hardened step-up cookie; return its value."""
    header = next(
        h for h in response.headers.get_list("set-cookie") if h.startswith(f"{_HOST_COOKIE}=")
    )
    lowered = header.lower()
    assert "; secure" in lowered and "; httponly" in lowered and "samesite=lax" in lowered
    assert "path=/" in lowered and "domain" not in lowered
    assert not any(
        h.startswith(f"{STEP_UP_BROWSER_COOKIE}=") for h in response.headers.get_list("set-cookie")
    )
    return header.split("=", 1)[1].split(";", 1)[0]


def _present(client: TestClient, name: str, secret: str) -> None:
    """Send only cookie *name*; a jar will not resend a Secure cookie over http."""
    client.cookies.delete(_HOST_COOKIE)
    client.cookies.delete(STEP_UP_BROWSER_COOKIE)
    client.cookies.set(name, secret)


def _https_reauth(h: _OidcHarness, begin: httpx.Response) -> str:
    """Run login and callback for a step-up begun on an HTTPS config; return the step-up id.

    Each hop first presents a tossed unprefixed cookie (refused), then the ``__Host-`` one.
    """
    assert begin.status_code == 200, begin.text
    secret = _assert_host_cookie(begin)
    client = h.client
    _present(client, STEP_UP_BROWSER_COOKIE, secret)
    assert client.get(begin.json()["login_url"], follow_redirects=False).status_code == 403
    _present(client, _HOST_COOKIE, secret)
    login = client.get(begin.json()["login_url"], follow_redirects=False)
    assert login.status_code == 302, login.text
    state_cookies = {}
    for header in login.headers.get_list("set-cookie"):
        name, _, rest = header.partition("=")
        state_cookies[name] = rest.split(";", 1)[0]
        client.cookies.set(name, state_cookies[name])
    state = parse_qs(urlsplit(login.headers["location"]).query)["state"][0]
    h.idp.issue(email=_ALICE, auth_time=int(time.time()))
    callback_url = f"/auth/callback?code=auth-code&state={state}"
    _present(client, STEP_UP_BROWSER_COOKIE, secret)
    assert client.get(callback_url, follow_redirects=False).status_code == 403
    for name, value in state_cookies.items():
        client.cookies.set(name, value)
    _present(client, _HOST_COOKIE, secret)
    callback = client.get(callback_url, follow_redirects=False)
    assert callback.status_code == 302, callback.text
    return begin.json()["step_up_id"]


def test_https_config_behind_a_proxy_hardens_the_approval_step_up_cookie(
    oidc_https: _OidcHarness,
) -> None:
    """The routes set and enforce ``__Host-`` + Secure from the config though requests are http."""
    _future, req_id = oidc_https.park()
    begin = oidc_https.client.post(f"/v1/approvals/requests/{req_id}/step-up/oidc", json=_ONCE)
    step_up_id = _https_reauth(oidc_https, begin)
    client = oidc_https.client
    secret = _assert_host_cookie(begin)
    approve = f"/v1/approvals/requests/{req_id}/approve"
    body = {**_ONCE, "step_up_id": step_up_id}
    _present(client, STEP_UP_BROWSER_COOKIE, secret)
    assert client.post(approve, json=body).status_code == 403
    _present(client, _HOST_COOKIE, secret)
    assert client.post(approve, json=body).status_code == 200


def test_https_config_behind_a_proxy_hardens_the_passkey_enrol_step_up_cookie(
    oidc_https: _OidcHarness,
) -> None:
    client = oidc_https.client
    started = client.post("/v1/passkeys/enrol/step-up/oidc", json={"return_to": "/"})
    step_up_id = _https_reauth(oidc_https, started)
    secret = _assert_host_cookie(started)
    body = {"name": "Phone", "step_up_id": step_up_id}
    _present(client, STEP_UP_BROWSER_COOKIE, secret)
    assert client.post("/v1/passkeys/enrol/begin", json=body).status_code == 403
    _present(client, _HOST_COOKIE, secret)
    assert client.post("/v1/passkeys/enrol/begin", json=body).status_code == 200


def test_step_up_cookies_secure_reads_the_accounts_config() -> None:
    def provider(base_url: str) -> UnifiedAuthProvider:
        accounts = AccountsConfig(
            cookie_secret=_COOKIE_SECRET,
            session_ttl_hours=8,
            base_url=base_url,
            init_admin_password=None,
            invite_ttl_seconds=60,
            magic_ttl_seconds=60,
        )
        return UnifiedAuthProvider(source="accounts", accounts_config=accounts)

    assert step_up_cookies_secure(provider("https://x.test")) is True
    assert step_up_cookies_secure(provider("http://localhost:8080")) is False


def test_https_step_up_ignores_an_unprefixed_cookie() -> None:
    tossed = _FakeRequest(cookies={STEP_UP_BROWSER_COOKIE: "evil"})
    assert browser_secret_from(tossed, secure=True) is None
    assert browser_secret_from(tossed, secure=False) == "evil"
    # bind_browser does not adopt a tossed secret either.
    secret, _ = _bound_cookie(tossed, secure=True)
    assert secret != "evil"
