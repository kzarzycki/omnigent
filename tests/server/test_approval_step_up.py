"""Approval broker step-up through the deployment's own sign-in (OIDC, password), beyond passkeys.

Covers the invariants of #2456: a privileged approval or passkey enrolment
always needs a fresh re-authentication; the session cookie alone never
approves; an OIDC re-authentication is bound to the user, the pending action
and its grant options, is fresh (``auth_time``), and is single-use; and the
minted Ed25519 grant is the same one a passkey approval mints.

And the rules ``/auth/reauth`` holds every method to (#3610): binding, one use
under a race, a minute's life, forged passkeys, password guessing, and the way
back to a mobile app.
"""

from __future__ import annotations

import asyncio
import functools
import json
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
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
from omnigent.server import app as server_app
from omnigent.server import mobile_handoff, step_up
from omnigent.server.accounts_config import AccountsConfig
from omnigent.server.admin_list import AdminList
from omnigent.server.android_asset_links import ASSET_LINKS_SHA256_ENV
from omnigent.server.approval_broker import ApprovalBroker
from omnigent.server.approval_signing import GrantSigner
from omnigent.server.auth import UnifiedAuthProvider
from omnigent.server.oidc import OIDCConfig, mint_session_cookie
from omnigent.server.passwords import InvalidPasswordError, hash_password
from omnigent.server.routes.approvals import create_approvals_router
from omnigent.server.routes.auth import create_auth_router
from omnigent.server.routes.passkeys import create_passkeys_router
from omnigent.server.routes.reauth import create_reauth_router
from omnigent.server.step_up import (
    PASSKEY_ENROL_ACTION,
    PASSKEYS_OFF_MESSAGE,
    STEP_UP_BROWSER_COOKIE,
    STEP_UP_OIDC_PROOF_ID,
    STEP_UP_PASSWORD_PROOF_ID,
    StepUpError,
    StepUpService,
    approval_action,
    bind_browser,
    browser_secret_from,
    oidc_step_up_available,
    passkeys_allowed,
    step_up_binding,
    step_up_cookies_secure,
)
from omnigent.server.webauthn_service import WebAuthnService
from omnigent.stores.approval_store import SqlAlchemyApprovalStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests.server._reauth_test_helper import ENROL, approval, reauth, reauth_proof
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
_ONCE = {"duration": "once", "scope": "session"}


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
        ambient = await client.post(url, json=_ONCE)
        assert ambient.status_code == 403
        wrong = await reauth(client, approval(req["id"], **_ONCE), password=_PASSWORD + "x")
        assert wrong.status_code == 403
        assert broker.list_pending("alice"), "a refused approval must leave the card pending"

        proof = await reauth_proof(client, approval(req["id"], **_ONCE), password=_PASSWORD)
        ok = await client.post(url, json={**_ONCE, "reauth_proof": proof})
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
        begun = await client.post("/auth/reauth/begin", json=approval(req_id, **_ONCE))
        challenge_id = begun.json()["challenge_id"]
        async with httpx.AsyncClient(
            transport=transport, base_url=_ACCOUNTS_ORIGIN, headers=runner_headers
        ) as runner:
            approve = f"/v1/approvals/requests/{req_id}/approve"
            for url, body in (
                (approve, {"duration": "until_revoked", "scope": "everywhere"}),
                (approve, {**_ONCE, "reauth_proof": "proof_forged"}),
                ("/auth/reauth/begin", approval(req_id, **_ONCE)),
                # Not even with the owner's own challenge and password.
                (
                    "/auth/reauth/finish",
                    {"challenge_id": challenge_id, "password": _PASSWORD},
                ),
                ("/auth/reauth/open", {"challenge_id": challenge_id}),
                ("/auth/reauth/exchange", {"code": "x", "code_verifier": "x" * 43}),
            ):
                attempt = await runner.post(url, json=body)
                assert attempt.status_code == 403, (url, body)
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
        self.token_seconds = 300

    def issue(self, *, email: str, auth_time: int | None) -> None:
        now = int(time.time())
        claims: dict[str, object] = {
            "iss": _ISSUER,
            "aud": _CLIENT_ID,
            "iat": now,
            "exp": now + self.token_seconds,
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
        "client_secret": "secret",  # pragma: allowlist secret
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

    def begin(self, action: dict) -> dict:
        begun = self.client.post("/auth/reauth/begin", json=action)
        assert begun.status_code == 200, begun.text
        return begun.json()

    def sso(self, action: dict, *, email: str, auth_time: int | None):
        """Begin a re-authentication and run the IdP round-trip.

        Returns the challenge id and the callback's response.
        """
        begun = self.begin(action)
        return begun["challenge_id"], self.visit_idp(
            begun["login_url"], email=email, auth_time=auth_time
        )

    def visit_idp(self, login_url: str, *, email: str, auth_time: int | None):
        login = self.client.get(login_url, follow_redirects=False)
        assert login.status_code == 302, login.text
        idp_params = parse_qs(urlsplit(login.headers["location"]).query)
        # The IdP is told to re-authenticate, not to reuse its session.
        assert idp_params["prompt"] == ["login"]
        assert idp_params["max_age"] == ["0"]
        state = idp_params["state"][0]
        self.idp.issue(email=email, auth_time=auth_time)
        return self.client.get(
            f"/auth/callback?code=auth-code&state={state}", follow_redirects=False
        )

    def finish(self, challenge_id: str, **answer: object) -> httpx.Response:
        return self.client.post(
            "/auth/reauth/finish", json={"challenge_id": challenge_id, **answer}
        )

    def sso_proof(self, action: dict) -> str:
        """Alice re-authenticates for *action* at the IdP; return the proof."""
        challenge_id, callback = self.sso(action, email=_ALICE, auth_time=int(time.time()))
        assert callback.status_code == 302, callback.text
        finished = self.finish(challenge_id)
        assert finished.status_code == 200, finished.text
        return finished.json()["proof"]

    def approve(self, request_id: str, choice: dict, proof: str | None) -> httpx.Response:
        return self.client.post(
            f"/v1/approvals/requests/{request_id}/approve",
            json={**choice, "reauth_proof": proof},
        )

    def deny(self, request_id: str) -> None:
        self.client.post(f"/v1/approvals/requests/{request_id}/deny")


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
    broker.step_up.configure(oidc=oidc_step_up_available(provider), passkeys=passkeys)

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
        create_reauth_router(broker, enabled=lambda: True, auth_provider=provider),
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


@_WITH_AND_WITHOUT_PASSKEYS
def test_oidc_step_up_approves_and_mints_a_grant(oidc: _OidcHarness) -> None:
    """A fresh OIDC re-auth of the card's owner approves it and mints a verifiable grant."""
    future, req_id = oidc.park()
    listed = oidc.client.get("/v1/approvals/requests").json()["data"]
    assert listed[0]["step_up_methods"] == ["oidc"]

    # The ambient session cookie alone is refused.
    assert oidc.approve(req_id, _ONCE, None).status_code == 403

    challenge_id, callback = oidc.sso(
        approval(req_id, **_ONCE), email=_ALICE, auth_time=int(time.time())
    )
    assert callback.status_code == 302, callback.text
    assert callback.headers["location"] == f"/inbox?reauth={challenge_id}"
    # The page goes on with its own session: a re-authentication hands out no new one.
    assert oidc.config.session_cookie_name not in callback.headers.get("set-cookie", "")

    finished = oidc.finish(challenge_id)
    assert finished.status_code == 200, finished.text
    assert finished.headers["cache-control"] == "no-store"
    assert finished.json()["expires_in"] <= 60
    proof = finished.json()["proof"]
    approved = oidc.approve(req_id, _ONCE, proof)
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

    # Single use: neither the spent proof nor the spent challenge approves another card.
    future2, req2 = oidc.park(target="git push origin dev")
    assert oidc.approve(req2, _ONCE, proof).status_code == 403
    assert oidc.finish(challenge_id).status_code == 403
    oidc.deny(req2)
    assert future2.result(timeout=5).status == "denied"


@_AUTH_TIME_CASES
def test_oidc_step_up_rejects_stale_auth_time(oidc: _OidcHarness) -> None:
    """An id_token whose auth_time predates the demand (IdP reused its session) is refused."""
    future, req_id = oidc.park()
    challenge_id, callback = oidc.sso(
        approval(req_id, **_ONCE), email=_ALICE, auth_time=int(time.time()) - 600
    )
    assert callback.status_code == 403
    assert oidc.finish(challenge_id).status_code == 403
    assert oidc.broker.store.list_live_grants(_ALICE, now=oidc.broker.now()) == []
    oidc.deny(req_id)
    future.result(timeout=5)


@_AUTH_TIME_CASES
def test_oidc_step_up_rejects_missing_auth_time(oidc: _OidcHarness) -> None:
    """Without auth_time, fresh re-authentication is unproven, so the step-up fails closed."""
    future, req_id = oidc.park()
    challenge_id, callback = oidc.sso(approval(req_id, **_ONCE), email=_ALICE, auth_time=None)
    assert callback.status_code == 403
    assert oidc.finish(challenge_id).status_code == 403
    oidc.deny(req_id)
    future.result(timeout=5)


def test_oidc_step_up_rejects_a_different_user(oidc: _OidcHarness) -> None:
    """Signing in at the IdP as someone else neither satisfies the step-up nor logs them in."""
    future, req_id = oidc.park()
    challenge_id, callback = oidc.sso(
        approval(req_id, **_ONCE), email=_BOB, auth_time=int(time.time())
    )
    assert callback.status_code == 403
    assert oidc.config.session_cookie_name not in callback.headers.get("set-cookie", "")
    assert oidc.finish(challenge_id).status_code == 403
    oidc.deny(req_id)
    future.result(timeout=5)


def test_oidc_step_up_is_bound_to_the_card_and_options(oidc: _OidcHarness) -> None:
    """An SSO proof for once/session cannot approve wider options, another card or for Bob."""
    # An MCP tool card: sudo cards refuse "everywhere" before any proof is checked.
    future, req_id = oidc.park(target="tracker__delete_ticket", action_kind="mcp_tool")
    other_future, other_id = oidc.park(target="tracker__read_ticket", action_kind="mcp_tool")
    action = approval(req_id, **_ONCE)
    wide = {"duration": "until_revoked", "scope": "everywhere"}
    assert oidc.approve(req_id, wide, oidc.sso_proof(action)).status_code == 403
    assert oidc.approve(other_id, _ONCE, oidc.sso_proof(action)).status_code == 403

    # Replaying the IdP's answer cannot verify a challenge again.
    challenge_id, callback = oidc.sso(action, email=_ALICE, auth_time=int(time.time()))
    assert callback.status_code == 302
    with pytest.raises(StepUpError, match="already used"):
        oidc.broker.step_up.record_sso(
            challenge_id,
            identity=_ALICE,
            auth_time=int(time.time()),
            browser_secret=oidc.client.cookies.get(STEP_UP_BROWSER_COOKIE),
        )

    # Bob, signed in to the same browser, gets no proof from Alice's re-authentication, nor any
    # use out of one she made, on her card or his own.
    alices_proof = oidc.sso_proof(action)
    bob_future, bob_id = oidc.park(target="tracker__delete_ticket", user=_BOB)
    oidc.sign_in(_BOB)
    assert oidc.finish(challenge_id).status_code == 403
    assert oidc.approve(req_id, _ONCE, alices_proof).status_code == 404
    assert oidc.approve(bob_id, _ONCE, alices_proof).status_code == 403
    oidc.deny(bob_id)
    bob_future.result(timeout=5)

    oidc.sign_in(_ALICE)
    finished = oidc.finish(challenge_id)
    ok = oidc.approve(req_id, _ONCE, finished.json()["proof"])
    assert ok.status_code == 200, ok.text
    assert future.result(timeout=5).approved
    oidc.deny(other_id)
    other_future.result(timeout=5)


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
        challenge_id, callback = oidc.sso(ENROL, email=_ALICE, auth_time=int(time.time()))
        assert callback.headers["location"] == f"/settings/passkeys?reauth={challenge_id}"
        proof = oidc.finish(challenge_id).json()["proof"]
        begin = oidc.client.post(
            "/v1/passkeys/enrol/begin", json={"name": name, "reauth_proof": proof}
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

        # Single use: the same proof cannot start another enrolment.
        replay = oidc.client.post(
            "/v1/passkeys/enrol/begin", json={"name": "Extra", "reauth_proof": proof}
        )
        assert replay.status_code == 403

    assert len(oidc.client.get("/v1/passkeys").json()["data"]) == 2

    # Ambient cookie alone still cannot add a third.
    assert oidc.client.post("/v1/passkeys/enrol/begin", json={"name": "Third"}).status_code == 403

    # With a passkey enrolled, it becomes the fastest approval method, and still works.
    future, req_id = oidc.park()
    begun = oidc.begin(approval(req_id, **_ONCE))
    assert begun["methods"] == ["passkey", "oidc"]
    finished = oidc.finish(
        begun["challenge_id"],
        credential=enrolled[1].authenticate(begun["options"], origin=_ORIGIN),
    )
    approved = oidc.approve(req_id, _ONCE, finished.json()["proof"])
    assert approved.status_code == 200, approved.text
    assert future.result(timeout=5).approved


def test_approval_step_up_cannot_enrol_a_passkey(oidc: _OidcHarness) -> None:
    """A proof made for an approval card is refused for passkey enrolment, and the reverse."""
    future, req_id = oidc.park()
    attempt = oidc.client.post(
        "/v1/passkeys/enrol/begin",
        json={"name": "Phone", "reauth_proof": oidc.sso_proof(approval(req_id, **_ONCE))},
    )
    assert attempt.status_code == 403
    assert oidc.approve(req_id, _ONCE, oidc.sso_proof(ENROL)).status_code == 403
    oidc.deny(req_id)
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

    begun = oidc.begin(approval(req_id, **_ONCE))
    assert begun["methods"] == ["oidc"] and "options" not in begun

    # A genuine card-bound assertion (its challenge made while passkeys were on) can't approve.
    oidc.broker.step_up.configure(oidc=True, passkeys=True)
    minted = oidc.begin(approval(req_id, **_ONCE))
    oidc.broker.step_up.configure(oidc=True, passkeys=False)
    by_passkey = oidc.finish(
        minted["challenge_id"],
        credential=passkey.authenticate(minted["options"], origin=_ORIGIN),
    )
    assert by_passkey.status_code == 403
    assert by_passkey.json()["detail"] == PASSKEYS_OFF_MESSAGE
    assert oidc.broker.store.list_live_grants(_ALICE, now=oidc.broker.now()) == []

    # Enrolment: no re-authentication for it, no finish, even for a valid registration.
    refused = oidc.client.post("/auth/reauth/begin", json=ENROL)
    assert refused.status_code == 403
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
    approved = oidc.approve(req_id, _ONCE, oidc.sso_proof(approval(req_id, **_ONCE)))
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


def _runner(oidc: _OidcHarness) -> TestClient:
    """An agent's client: the owner's identity, but a runner's credentials."""
    provider = UnifiedAuthProvider(source="oidc", oidc_config=oidc.config)
    runner_token = provider.mint_runner_token(_ALICE, ttl_seconds=600)
    assert runner_token is not None
    return _second_client(oidc, Authorization=f"Bearer {runner_token}")


def test_runner_token_cannot_enrol_a_passkey_via_step_up(oidc: _OidcHarness) -> None:
    """Exploit 1A: the agent's runner token can neither start nor redeem an enrolment step-up."""
    with _runner(oidc) as agent:
        # The owner completes a real re-authentication in their browser; the agent can't use it.
        challenge_id, callback = oidc.sso(ENROL, email=_ALICE, auth_time=int(time.time()))
        assert callback.status_code == 302
        proof = oidc.sso_proof(ENROL)
        for path, body in (
            ("/auth/reauth/begin", ENROL),
            ("/auth/reauth/finish", {"challenge_id": challenge_id}),
            ("/v1/passkeys/enrol/begin", {"name": "Rogue", "reauth_proof": proof}),
            ("/v1/passkeys/enrol/finish", {"challenge_id": "x", "credential": {"id": "x"}}),
        ):
            attempt = agent.post(path, json=body)
            assert attempt.status_code == 403, (path, attempt.text)
    assert oidc.broker.store.list_passkeys(_ALICE) == []
    # The proof is still the owner's to use.
    begin = oidc.client.post(
        "/v1/passkeys/enrol/begin", json={"name": "Phone", "reauth_proof": proof}
    )
    assert begin.status_code == 200, begin.text


def test_runner_token_cannot_start_or_redeem_an_approval_step_up(oidc: _OidcHarness) -> None:
    """Exploit 1B: the runner token cannot start a wildcard step-up nor approve with one."""
    future, req_id = oidc.park(target="tracker__delete_ticket", action_kind="mcp_tool")
    wide = {"duration": "until_revoked", "scope": "everywhere", "target_pattern": "*"}
    with _runner(oidc) as agent:
        assert agent.post("/auth/reauth/begin", json=approval(req_id, **wide)).status_code == 403
        narrow = approval(req_id, **_ONCE)
        attempt = agent.post(
            f"/v1/approvals/requests/{req_id}/approve",
            json={**_ONCE, "reauth_proof": oidc.sso_proof(narrow)},
        )
        assert attempt.status_code == 403, attempt.text
    assert oidc.broker.store.list_live_grants(_ALICE, now=oidc.broker.now()) == []
    oidc.deny(req_id)
    assert future.result(timeout=5).status == "denied"


def test_step_up_is_bound_to_the_browser_that_started_it(oidc: _OidcHarness) -> None:
    """Another browser (even Alice's own) can neither sign in for nor redeem someone's step-up."""
    future, req_id = oidc.park(target="tracker__delete_ticket", action_kind="mcp_tool")
    action = approval(req_id, **_ONCE)
    alice_cookie = oidc.client.cookies.get(oidc.config.session_cookie_name)
    assert alice_cookie is not None
    with _second_client(oidc) as other:
        other.cookies.set(oidc.config.session_cookie_name, alice_cookie)
        # Started in the other client: the owner's browser cannot sign in for it.
        started = other.post("/auth/reauth/begin", json=action)
        assert started.status_code == 200, started.text
        oidc.begin(action)  # the owner's browser has a cookie of its own
        lured = oidc.client.get(started.json()["login_url"], follow_redirects=False)
        assert lured.status_code == 403

        # Verified by the owner's browser: the other client cannot redeem it.
        challenge_id, callback = oidc.sso(action, email=_ALICE, auth_time=int(time.time()))
        assert callback.status_code == 302
        stolen = other.post("/auth/reauth/finish", json={"challenge_id": challenge_id})
        assert stolen.status_code == 403
    ok = oidc.approve(req_id, _ONCE, oidc.finish(challenge_id).json()["proof"])
    assert ok.status_code == 200, ok.text
    assert future.result(timeout=5).approved


def test_oidc_step_up_tolerates_a_small_idp_clock_lag(oidc: _OidcHarness) -> None:
    """An auth_time 2 s behind our clock (IdP clock skew) is still a fresh re-authentication."""
    challenge_id, callback = oidc.sso(ENROL, email=_ALICE, auth_time=int(time.time()) - 2)
    assert callback.status_code == 302, callback.text
    assert oidc.finish(challenge_id).status_code == 200


def test_max_age_0_works_where_the_idp_caps_the_token_at_it(oidc: _OidcHarness) -> None:
    """Microsoft Entra ID ends the id_token at auth_time + max_age, so on arrival it is over."""
    oidc.idp.token_seconds = 0
    assert oidc.sso_proof(ENROL)


@pytest.mark.parametrize("oidc", [{"require_reauth": False}], indirect=True)
def test_the_login_must_follow_the_trip_to_the_idp(oidc: _OidcHarness) -> None:
    """A login after the challenge, but before the browser was sent to the IdP, is not fresh."""
    service = oidc.broker.step_up
    clock, service._clock = service._clock, lambda: int(time.time()) - 50
    begun = oidc.begin(ENROL)
    service._clock = clock
    callback = oidc.visit_idp(begun["login_url"], email=_ALICE, auth_time=int(time.time()) - 30)
    assert callback.status_code == 403


def test_oidc_step_up_rejects_an_auth_time_in_milliseconds(oidc: _OidcHarness) -> None:
    """A far-future auth_time would otherwise read as fresh for ever."""
    challenge_id, callback = oidc.sso(ENROL, email=_ALICE, auth_time=int(time.time()) * 1000)
    assert callback.status_code == 403
    assert oidc.finish(challenge_id).status_code == 403


def test_a_challenge_at_the_idp_accepts_nothing_else(oidc: _OidcHarness) -> None:
    """Leaving for the IdP keeps the challenge alive longer, but only for the IdP's answer."""
    passkey = _seed_passkey(oidc.broker, _ALICE)
    begun = oidc.begin(ENROL)
    assert oidc.client.get(begun["login_url"], follow_redirects=False).status_code == 302
    credential = passkey.authenticate(begun["options"], origin=_ORIGIN)
    assert oidc.finish(begun["challenge_id"], credential=credential).status_code == 403
    assert oidc.finish(begun["challenge_id"]).status_code == 403


def test_only_the_reauth_page_is_served_under_auth() -> None:
    assert not server_app._is_web_ui_api_fallback_path("auth/reauth")
    assert server_app._is_web_ui_api_fallback_path("auth/reauth/begin")
    assert server_app._is_web_ui_api_fallback_path("auth/other")


def test_sso_return_ignores_the_urls_own_return_to(oidc: _OidcHarness) -> None:
    """No open redirect: the server alone picks where a re-authentication comes back to."""
    begun = oidc.begin(ENROL)
    callback = oidc.visit_idp(
        f"{begun['login_url']}&return_to=https://evil.example.test/",
        email=_ALICE,
        auth_time=int(time.time()),
    )
    assert callback.headers["location"] == f"/settings/passkeys?reauth={begun['challenge_id']}"
    refused = oidc.client.post(
        "/auth/reauth/begin", json={**ENROL, "return_to": "https://evil.example.test/"}
    )
    assert refused.status_code == 422


# ── Every method, one set of rules ──────────────────────────────

_ALICE_PASSWORD = "alice-battery-staple"  # pragma: allowlist secret
_BOB_PASSWORD = "bob-battery-staple"  # pragma: allowlist secret
_APP_LINK = "omnigent://reauth/callback?state=s1"
# The worked example of RFC 7636, Appendix B, so the server is checked against the standard.
_VERIFIER = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"  # pragma: allowlist secret
_PKCE = {
    "code_challenge": "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM",  # pragma: allowlist secret
    "code_challenge_method": "S256",
}


def _later(monkeypatch: pytest.MonkeyPatch, seconds: float) -> None:
    """Move the clock re-authentications expire by, leaving the event loop's alone."""
    now = time.monotonic() + seconds
    clock = SimpleNamespace(monotonic=lambda: now, time=time.time)
    monkeypatch.setattr(step_up, "time", clock)
    monkeypatch.setattr(mobile_handoff, "time", clock)


_EVERY_METHOD = pytest.mark.parametrize("method", ["passkey", "password", "oidc"])


class _Server:
    """A server offering all three methods, with Alice and Bob and Alice's passkey."""

    def __init__(self, oidc: _OidcHarness) -> None:
        self.http = oidc
        self.service = oidc.broker.step_up
        self.passkey = _seed_passkey(oidc.broker, _ALICE)
        hashes = {_ALICE: hash_password(_ALICE_PASSWORD), _BOB: hash_password(_BOB_PASSWORD)}
        self.service.configure(oidc=True, password_hash_lookup=hashes.get)

    def prove(self, method: str, action: dict) -> str:
        """Alice re-authenticates for *action* with *method*; return the proof."""
        if method == "oidc":
            return self.http.sso_proof(action)
        finished = self.finish_with(method, self.http.begin(action))
        assert finished.status_code == 200, finished.text
        return finished.json()["proof"]

    def finish_with(self, method: str, begun: dict) -> httpx.Response:
        answer = (
            {"password": _ALICE_PASSWORD}
            if method == "password"
            else {"credential": self.passkey.authenticate(begun["options"], origin=_ORIGIN)}
        )
        return self.http.finish(begun["challenge_id"], **answer)

    def grants(self) -> list:
        broker = self.http.broker
        return [
            grant
            for user in (_ALICE, _BOB)
            for grant in broker.store.list_live_grants(user, now=broker.now())
        ]


@pytest.fixture
def server(oidc: _OidcHarness) -> _Server:
    return _Server(oidc)


@_EVERY_METHOD
def test_a_proof_only_works_for_its_user_card_and_options(server: _Server, method: str) -> None:
    http = server.http
    alice_future, alices = http.park("tracker__a", action_kind="mcp_tool")
    other_future, other = http.park("tracker__b", action_kind="mcp_tool")
    bob_future, bobs = http.park("tracker__a", user=_BOB, action_kind="mcp_tool")
    action = approval(alices, **_ONCE)

    assert http.approve(alices, _ONCE, None).status_code == 403
    assert http.approve(other, _ONCE, server.prove(method, action)).status_code == 403
    for wider in (
        {**_ONCE, "duration": "1h"},
        {**_ONCE, "scope": "host"},
        {**_ONCE, "target_pattern": "tracker__*"},
    ):
        assert http.approve(alices, wider, server.prove(method, action)).status_code == 403
    proof = server.prove(method, action)
    http.sign_in(_BOB)
    assert http.approve(bobs, _ONCE, proof).status_code == 403
    assert server.grants() == []

    http.sign_in(_ALICE)
    ok = http.approve(alices, _ONCE, server.prove(method, action))
    assert ok.status_code == 200, ok.text
    assert alice_future.result(timeout=5).approved
    http.deny(other)
    http.sign_in(_BOB)
    http.deny(bobs)
    other_future.result(timeout=5)
    bob_future.result(timeout=5)


def test_the_binding_covers_every_part_of_the_action() -> None:
    """Changing the user, card, command, any grant option or the nonce changes the binding."""
    constraints = {"hid": "h", "argv": ["/usr/bin/id"], "cwd": "/", "ruid": 0, "nonce": "n"}
    base = {
        "request_id": "apr_1",
        "action_kind": "sudo",
        "target_pattern": "/usr/bin/id",
        "duration": "once",
        "scope_type": "session",
        "scope_value": "conv_1",
        "exec_constraints": constraints,
    }
    changes = [
        {"request_id": "apr_2"},
        {"action_kind": "mcp_tool"},
        {"target_pattern": "/usr/bin/true"},
        {"duration": "1h"},
        {"scope_type": "host"},
        {"scope_value": "conv_2"},
        *({"exec_constraints": {**constraints, key: "changed"}} for key in constraints),
        {"exec_constraints": None},
    ]
    actions = [approval_action(**base), *(approval_action(**{**base, **c}) for c in changes)]
    actions.append(PASSKEY_ENROL_ACTION)
    bindings = {step_up_binding(user_id="alice", action=a, nonce=b"1" * 32) for a in actions}
    bindings.add(step_up_binding(user_id="bob", action=actions[0], nonce=b"1" * 32))
    bindings.add(step_up_binding(user_id="alice", action=actions[0], nonce=b"2" * 32))
    assert len(bindings) == len(actions) + 2
    # What the page shows is no part of it, and the same action always binds the same.
    shown = approval_action(**base, summary={"target": "x"})
    assert step_up_binding(user_id="alice", action=shown, nonce=b"1" * 32) in bindings


def _race(attempt: Callable[[], object], contenders: int = 16) -> list[object]:
    """Run *attempt* in many threads at once; return the results that were not refused."""
    start = threading.Barrier(contenders)

    def run(_index: int) -> object | None:
        start.wait(timeout=10)
        try:
            return attempt()
        except StepUpError:
            return None

    with ThreadPoolExecutor(contenders) as pool:
        return [won for won in pool.map(run, range(contenders)) if won is not None]


def test_concurrent_replays_leave_one_winner(server: _Server) -> None:
    """A proof, a challenge and an app's code are each spent once, however many race for it."""
    service = server.service
    proof = server.prove("password", ENROL)
    spend = functools.partial(service.consume, proof, user_id=_ALICE, action=PASSKEY_ENROL_ACTION)
    assert len(_race(spend)) == 1

    begun = server.http.begin(ENROL)
    credential = server.passkey.authenticate(begun["options"], origin=_ORIGIN)
    finish = functools.partial(
        service.finish, begun["challenge_id"], user_id=_ALICE, browser_secret=None
    )
    assert len(_race(functools.partial(finish, credential=credential))) == 1

    # A right password, as often as the rate limit lets it through.
    begun = server.http.begin(ENROL)
    finish = functools.partial(
        service.finish, begun["challenge_id"], user_id=_ALICE, browser_secret=None
    )
    assert len(_race(functools.partial(finish, password=_ALICE_PASSWORD), contenders=5)) == 1

    code = _app_code(server, ENROL)
    trade = functools.partial(service.exchange, code, _VERIFIER, user_id=_ALICE)
    assert len(_race(trade)) == 1


@_EVERY_METHOD
def test_a_proof_lasts_at_most_a_minute(
    server: _Server, method: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert step_up.CHALLENGE_TTL_SECONDS <= 60 and step_up.PROOF_TTL_SECONDS <= 60
    future, req_id = server.http.park()
    proof = server.prove(method, approval(req_id, **_ONCE))
    with monkeypatch.context() as patch:
        _later(patch, 61)
        assert server.http.approve(req_id, _ONCE, proof).status_code == 403
    proof = server.prove(method, approval(req_id, **_ONCE))
    _later(monkeypatch, 55)
    assert server.http.approve(req_id, _ONCE, proof).status_code == 200
    future.result(timeout=5)


@pytest.mark.parametrize("method", ["passkey", "password"])
def test_a_challenge_lasts_at_most_a_minute(
    server: _Server, method: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    begun = server.http.begin(ENROL)
    _later(monkeypatch, 61)
    assert server.finish_with(method, begun).status_code == 403
    assert server.http.client.get(begun["login_url"], follow_redirects=False).status_code == 403


@pytest.mark.parametrize(
    ("tamper", "origin"),
    [
        ({"user_verified": False}, _ORIGIN),
        ({"rp_id_override": "evil.example.test"}, _ORIGIN),
        ({"challenge_override": "AAAA"}, _ORIGIN),
        ({}, "https://evil.example.test"),
        ({}, "http://omnigent.example.test"),
        ({}, "https://omnigent.example.test:8443"),
        ({}, "android:apk-key-hash:q6urq6urq6urq6urq6urq6urq6urq6urq6urq6urq6s"),
    ],
    ids=["uv=0", "rp-id", "challenge", "origin", "scheme", "port", "unlisted-app"],
)
def test_a_forged_passkey_assertion_is_refused(
    server: _Server, tamper: dict, origin: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(ASSET_LINKS_SHA256_ENV, raising=False)
    begun = server.http.begin(ENROL)
    assert begun["options"]["userVerification"] == "required"
    forged = server.passkey.authenticate(begun["options"], origin=origin, **tamper)
    assert server.http.finish(begun["challenge_id"], credential=forged).status_code == 403
    # The attempt used the challenge up, so there is no second guess.
    assert server.finish_with("passkey", begun).status_code == 403


def test_an_app_the_server_vouches_for_may_sign(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(ASSET_LINKS_SHA256_ENV, ":".join(["AB"] * 32))
    begun = server.http.begin(ENROL)
    origin = "android:apk-key-hash:q6urq6urq6urq6urq6urq6urq6urq6urq6urq6urq6s"
    credential = server.passkey.authenticate(begun["options"], origin=origin)
    assert server.http.finish(begun["challenge_id"], credential=credential).status_code == 200


def test_an_assertion_for_one_card_cannot_answer_another(server: _Server) -> None:
    future, req_id = server.http.park()
    mine = server.http.begin(approval(req_id, **_ONCE))
    other = server.http.begin(ENROL)
    assert mine["options"]["challenge"] != other["options"]["challenge"]
    credential = server.passkey.authenticate(mine["options"], origin=_ORIGIN)
    assert server.http.finish(other["challenge_id"], credential=credential).status_code == 403
    server.http.deny(req_id)
    future.result(timeout=5)


def test_a_signature_counter_never_goes_back(server: _Server) -> None:
    """A cloned passkey, whose counter fell behind, is refused, also when it races the real one."""
    server.prove("passkey", ENROL)
    server.passkey.sign_count = 0
    clone = server.finish_with("passkey", server.http.begin(ENROL))
    assert clone.status_code == 403
    assert "sign count" in clone.json()["detail"]

    store = server.http.broker.store
    (stored,) = store.list_passkeys(_ALICE)
    assert store.record_passkey_use(stored.id, _ALICE, new_sign_count=9) is True
    assert store.record_passkey_use(stored.id, _ALICE, new_sign_count=9) is False
    assert store.record_passkey_use(stored.id, _ALICE, new_sign_count=0) is False
    assert store.list_passkeys(_ALICE)[0].sign_count == 9


def test_a_passkey_without_a_counter_keeps_working(server: _Server) -> None:
    for _ in range(2):
        server.passkey.sign_count = -1  # the helper adds one: synced passkeys always send 0
        server.prove("passkey", ENROL)


def test_password_guesses_are_rate_limited(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    begun = server.http.begin(ENROL)
    for _ in range(step_up.PASSWORD_ATTEMPTS):
        wrong = server.http.finish(begun["challenge_id"], password="guess")
        assert wrong.status_code == 403
    # Now even the right one is refused, on this challenge and on a new one.
    for challenge in (begun, server.http.begin(ENROL)):
        limited = server.finish_with("password", challenge)
        assert limited.status_code == 429
        assert int(limited.headers["retry-after"]) > 0
    # Another user is not held up, and the owner's other methods still work.
    server.prove("passkey", ENROL)
    server.http.sign_in(_BOB)
    bobs = server.http.finish(server.http.begin(ENROL)["challenge_id"], password=_BOB_PASSWORD)
    assert bobs.status_code == 200
    server.http.sign_in(_ALICE)
    _later(monkeypatch, step_up.PASSWORD_WINDOW_SECONDS + 1)
    server.prove("password", ENROL)


def test_a_right_password_clears_the_failures(server: _Server) -> None:
    for _ in range(2 * step_up.PASSWORD_ATTEMPTS):
        begun = server.http.begin(ENROL)
        assert server.http.finish(begun["challenge_id"], password="typo").status_code == 403
        assert server.finish_with("password", begun).status_code == 200


def test_parallel_password_guesses_share_the_limit(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    checked = []

    def slow_check(password: str, password_hash: str) -> None:
        checked.append(password)
        time.sleep(0.05)
        raise InvalidPasswordError("wrong")

    monkeypatch.setattr(step_up, "verify_password", slow_check)
    challenge_id = server.http.begin(ENROL)["challenge_id"]
    guess = functools.partial(
        server.service.finish,
        challenge_id,
        user_id=_ALICE,
        browser_secret=None,
        password="guess",  # pragma: allowlist secret
    )
    assert _race(guess) == []
    assert len(checked) == step_up.PASSWORD_ATTEMPTS


def test_only_its_user_can_finish_a_challenge(server: _Server) -> None:
    """Bob, or nobody, answering Alice's challenge with her own password gets no proof."""
    begun = server.http.begin(ENROL)
    server.http.sign_in(_BOB)
    assert server.finish_with("password", begun).status_code == 403
    with _second_client(server.http) as signed_out:
        nobody = signed_out.post(
            "/auth/reauth/finish",
            json={"challenge_id": begun["challenge_id"], "password": _ALICE_PASSWORD},
        )
        assert nobody.status_code == 403
        assert signed_out.post("/auth/reauth/begin", json=ENROL).status_code == 401


def test_one_answer_at_a_time(server: _Server) -> None:
    begun = server.http.begin(ENROL)
    credential = server.passkey.authenticate(begun["options"], origin=_ORIGIN)
    both = server.http.finish(
        begun["challenge_id"], credential=credential, password=_ALICE_PASSWORD
    )
    assert both.status_code == 403


def test_cross_site_requests_are_refused(server: _Server) -> None:
    evil = server.http.client.post(
        "/auth/reauth/begin", json=ENROL, headers={"Origin": "https://evil.example.test"}
    )
    assert evil.status_code == 403
    # A form post, which a browser sends across sites without asking.
    form = server.http.client.post(
        "/auth/reauth/begin", content=json.dumps(ENROL), headers={"Content-Type": "text/plain"}
    )
    assert form.status_code == 415


def test_the_old_routes_and_fields_are_gone(server: _Server) -> None:
    future, req_id = server.http.park()
    card = f"/v1/approvals/requests/{req_id}"
    for path in (
        f"{card}/challenge",
        f"{card}/step-up/oidc",
        "/v1/passkeys/enrol/step-up/oidc",
        "/v1/passkeys/enrol/proof-challenge",
    ):
        assert server.http.client.post(path, json=_ONCE).status_code in (404, 405), path
    # A right password sent straight to the action is not a proof.
    direct = server.http.client.post(
        f"{card}/approve", json={**_ONCE, "password": _ALICE_PASSWORD}
    )
    assert direct.status_code == 422
    server.http.deny(req_id)
    future.result(timeout=5)


# ── A mobile app, through a system browser tab ──────────────────


def _open_tab(server: _Server, action: dict) -> tuple[TestClient, dict]:
    """The app begins, and a browser without the app's session opens the page it was given."""
    begun = server.http.begin({**action, "redirect_uri": _APP_LINK, **_PKCE})
    assert begun["url"] == f"/auth/reauth?challenge={begun['challenge_id']}"
    assert "options" not in begun and "login_url" not in begun
    tab = _second_client(server.http)
    opened = tab.post("/auth/reauth/open", json={"challenge_id": begun["challenge_id"]})
    assert opened.status_code == 200, opened.text
    return tab, opened.json()


def _app_code(server: _Server, action: dict) -> str:
    """Alice re-authenticates in the tab; return the code its link brings the app."""
    tab, opened = _open_tab(server, action)
    finished = tab.post(
        "/auth/reauth/finish",
        json={"challenge_id": opened["challenge_id"], "password": _ALICE_PASSWORD},
    )
    assert finished.status_code == 200, finished.text
    assert set(finished.json()) == {"redirect_url"}, "the tab itself gets no proof"
    link = finished.json()["redirect_url"]
    assert link.startswith(f"{_APP_LINK}&code=")
    return link.removeprefix(f"{_APP_LINK}&code=")


def _exchange(server: _Server, code: str, verifier: str | None = _VERIFIER) -> httpx.Response:
    return server.http.client.post(
        "/auth/reauth/exchange", json={"code": code, "code_verifier": verifier}
    )


def test_the_app_approves_through_a_browser_tab(server: _Server) -> None:
    future, req_id = server.http.park()
    tab, opened = _open_tab(server, approval(req_id, **_ONCE))
    # The page can say what is being approved, and for whom.
    assert (opened["user_id"], opened["purpose"]) == (_ALICE, "approval")
    assert opened["action"]["target"] == "git push origin main"
    assert opened["action"]["duration"] == "once"
    credential = server.passkey.authenticate(opened["options"], origin=_ORIGIN)
    finished = tab.post(
        "/auth/reauth/finish",
        json={"challenge_id": opened["challenge_id"], "credential": credential},
    )
    code = finished.json()["redirect_url"].removeprefix(f"{_APP_LINK}&code=")
    # The code is no proof by itself.
    assert server.http.approve(req_id, _ONCE, code).status_code == 403

    proof = _exchange(server, code).json()["proof"]
    ok = server.http.approve(req_id, _ONCE, proof)
    assert ok.status_code == 200, ok.text
    assert future.result(timeout=5).approved
    assert _exchange(server, code).status_code == 403


def test_the_app_can_use_sso_in_the_tab(server: _Server) -> None:
    tab, opened = _open_tab(server, ENROL)
    app = server.http.client
    server.http.client = tab
    try:
        callback = server.http.visit_idp(
            opened["login_url"], email=_ALICE, auth_time=int(time.time())
        )
        assert callback.headers["location"] == (f"/auth/reauth?challenge={opened['challenge_id']}")
        assert server.http.config.session_cookie_name not in tab.cookies
        again = tab.post("/auth/reauth/open", json={"challenge_id": opened["challenge_id"]})
        assert again.json()["sso_verified"] is True
        link = server.http.finish(opened["challenge_id"]).json()["redirect_url"]
    finally:
        server.http.client = app
    assert _exchange(server, link.removeprefix(f"{_APP_LINK}&code=")).status_code == 200


@pytest.mark.parametrize("verifier", [None, "", "a" * 43, _VERIFIER[:-1], _VERIFIER + "="])
def test_an_intercepted_code_needs_the_apps_verifier(
    server: _Server, verifier: str | None
) -> None:
    code = _app_code(server, ENROL)
    assert _exchange(server, code, verifier).status_code == 403
    assert _exchange(server, code).status_code == 403, "a wrong try uses the code up"


def test_a_code_is_only_for_the_user_who_asked(server: _Server) -> None:
    code = _app_code(server, ENROL)
    server.http.sign_in(_BOB)
    assert _exchange(server, code).status_code == 403


def test_the_detour_through_the_app_adds_no_time(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    future, req_id = server.http.park()
    code = _app_code(server, approval(req_id, **_ONCE))
    with monkeypatch.context() as patch:
        _later(patch, 50)
        proof = _exchange(server, code).json()["proof"]
    with monkeypatch.context() as patch:
        _later(patch, 61)
        assert server.http.approve(req_id, _ONCE, proof).status_code == 403
    server.http.deny(req_id)
    future.result(timeout=5)


def test_the_first_tab_keeps_the_challenge(server: _Server) -> None:
    begun = server.http.begin({**ENROL, "redirect_uri": _APP_LINK, **_PKCE})
    body = {"challenge_id": begun["challenge_id"]}
    answer = {**body, "password": _ALICE_PASSWORD}
    with _second_client(server.http) as tab, _second_client(server.http) as thief:
        # Nobody can answer before a tab claimed it, the app included.
        assert server.http.client.post("/auth/reauth/finish", json=answer).status_code == 403
        assert tab.post("/auth/reauth/open", json=body).status_code == 200
        assert thief.post("/auth/reauth/open", json=body).status_code == 403
        assert thief.post("/auth/reauth/finish", json=answer).status_code == 403
        assert tab.post("/auth/reauth/finish", json=answer).status_code == 200


def test_a_web_challenge_cannot_be_opened_as_an_apps(server: _Server) -> None:
    """Only an app's challenge works without a session, so a leaked web one is useless."""
    begun = server.http.begin(ENROL)
    with _second_client(server.http) as other:
        for browser in (other, server.http.client):
            opened = browser.post(
                "/auth/reauth/open", json={"challenge_id": begun["challenge_id"]}
            )
            assert opened.status_code == 403


@pytest.mark.parametrize(
    "redirect_uri",
    [
        "https://evil.example.test/callback",
        "//evil.example.test",
        "/inbox",
        "javascript:alert(1)",
        "omnigent:callback",
        "omnigent://",
        "omnigent://user@evil.example.test/",
        "omnigent://reauth/#https://evil.example.test",
        "omnigent://reauth/\\evil",
        "omnigent://reauth/cb\n",
        "omnigent://reauth/cb?code=planted",
        "omnigent://reauth/cb?state=a&code=",
        "OMNIGENT-EVIL://reauth",
        "xomnigent://reauth",
    ],
)
def test_a_code_goes_only_to_the_apps_link(server: _Server, redirect_uri: str) -> None:
    refused = server.http.client.post(
        "/auth/reauth/begin", json={**ENROL, "redirect_uri": redirect_uri, **_PKCE}
    )
    assert refused.status_code == 400, refused.text


@pytest.mark.parametrize(
    "pkce",
    [
        {},
        {"code_challenge": _PKCE["code_challenge"]},
        {"code_challenge": _PKCE["code_challenge"], "code_challenge_method": "plain"},
        {"code_challenge": "short", "code_challenge_method": "S256"},
    ],
)
def test_an_app_link_needs_an_s256_challenge(server: _Server, pkce: dict) -> None:
    refused = server.http.client.post(
        "/auth/reauth/begin", json={**ENROL, "redirect_uri": _APP_LINK, **pkce}
    )
    assert refused.status_code == 400
    orphan = server.http.client.post("/auth/reauth/begin", json={**ENROL, **_PKCE})
    assert orphan.status_code == 400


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


def _service(oidc: _OidcHarness) -> tuple[StepUpService, str]:
    """The server's own service, and a challenge of Alice's that browser "b" took to the IdP."""
    service = oidc.broker.step_up
    challenge = service.begin(
        user_id=_ALICE, action=PASSKEY_ENROL_ACTION, browser_secret="b", webauthn=None
    )
    service.start_sso(challenge.challenge_id, "b")
    return service, challenge.challenge_id


def test_step_up_ticket_expires(oidc: _OidcHarness, monkeypatch: pytest.MonkeyPatch) -> None:
    """Neither an unverified nor a verified SSO challenge outlives its time."""
    service, challenge_id = _service(oidc)
    _later(monkeypatch, 301)
    with pytest.raises(StepUpError, match="missing or expired"):
        service.record_sso(
            challenge_id, identity=_ALICE, auth_time=int(time.time()), browser_secret="b"
        )
    monkeypatch.undo()

    service, challenge_id = _service(oidc)
    service.record_sso(
        challenge_id, identity=_ALICE, auth_time=int(time.time()), browser_secret="b"
    )
    _later(monkeypatch, 61)
    with pytest.raises(StepUpError, match="missing or expired"):
        service.finish(challenge_id, user_id=_ALICE, browser_secret="b")


def test_step_up_ticket_needs_an_auth_time(oidc: _OidcHarness) -> None:
    """A challenge is never verified without auth_time, whatever its caller checked first."""
    service, challenge_id = _service(oidc)
    with pytest.raises(StepUpError, match="did not report when"):
        service.record_sso(challenge_id, identity=_ALICE, auth_time=None, browser_secret="b")
    with pytest.raises(StepUpError, match="did not re-authenticate"):
        service.record_sso(
            challenge_id, identity=_ALICE, auth_time=int(time.time()) - 60, browser_secret="b"
        )
    with pytest.raises(StepUpError, match="has not completed"):
        service.finish(challenge_id, user_id=_ALICE, browser_secret="b")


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


def test_https_config_behind_a_proxy_hardens_the_step_up_cookie(oidc_https: _OidcHarness) -> None:
    """The routes set and enforce ``__Host-`` + Secure from the config though requests are http.

    Each hop first presents a tossed unprefixed cookie (refused), then the ``__Host-`` one.
    """
    client = oidc_https.client
    begin = client.post("/auth/reauth/begin", json=ENROL)
    secret = _assert_host_cookie(begin)
    login_url = begin.json()["login_url"]
    _present(client, STEP_UP_BROWSER_COOKIE, secret)
    assert client.get(login_url, follow_redirects=False).status_code == 403
    _present(client, _HOST_COOKIE, secret)
    login = client.get(login_url, follow_redirects=False)
    assert login.status_code == 302, login.text
    for header in login.headers.get_list("set-cookie"):
        name, _, rest = header.partition("=")
        client.cookies.set(name, rest.split(";", 1)[0])
    state = parse_qs(urlsplit(login.headers["location"]).query)["state"][0]
    oidc_https.idp.issue(email=_ALICE, auth_time=int(time.time()))
    callback_url = f"/auth/callback?code=auth-code&state={state}"
    _present(client, STEP_UP_BROWSER_COOKIE, secret)
    assert client.get(callback_url, follow_redirects=False).status_code == 403
    _present(client, _HOST_COOKIE, secret)
    callback = client.get(callback_url, follow_redirects=False)
    assert callback.status_code == 302, callback.text

    challenge_id = begin.json()["challenge_id"]
    _present(client, STEP_UP_BROWSER_COOKIE, secret)
    assert oidc_https.finish(challenge_id).status_code == 403
    _present(client, _HOST_COOKIE, secret)
    assert oidc_https.finish(challenge_id).status_code == 200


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
    assert secret != "evil"  # pragma: allowlist secret
