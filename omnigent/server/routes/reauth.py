"""``/auth/reauth/*``: the one way to re-authenticate for a privileged action.

Approving a hard-approval card (``osudo``, a gated tool, network egress) and
enrolling a passkey both run it, on the web and in the mobile apps, with a passkey,
the account password or a fresh SSO sign-in (:mod:`omnigent.server.step_up`).

On the web, the page that needs it calls ``begin``, then ``finish`` with the passkey
or password, and gets a single-use proof to send with the action. For SSO it sends
the browser to ``login_url`` in between.

A mobile app calls ``begin`` with an ``omnigent://`` link and a PKCE challenge, and
opens the returned ``url`` in a system browser tab. That page (``GET /auth/reauth``,
served by the web client) needs no session: it claims the challenge with ``open``,
and ``finish`` answers with the app's link carrying a one-time code, which the app
trades at ``exchange`` for the proof.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any, Literal, NoReturn

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from omnigent.server.approval_broker import (
    ApprovalBroker,
    ApprovalConflictError,
    ApprovalInvalidInputError,
    ApprovalNotFoundError,
)
from omnigent.server.auth import RESERVED_USER_LOCAL, AuthProvider
from omnigent.server.mobile_handoff import is_s256_challenge
from omnigent.server.routes._auth_helpers import get_user_id, require_human_caller, require_user
from omnigent.server.routes._content_type import require_json_content_type
from omnigent.server.routes._oauth import NO_STORE_HEADERS
from omnigent.server.routes._origin import require_trusted_origin
from omnigent.server.step_up import (
    CHALLENGE_TTL_SECONDS,
    PASSKEY_ENROL_ACTION,
    PASSWORD_WINDOW_SECONDS,
    PROOF_TTL_SECONDS,
    REAUTH_PAGE_PATH,
    AppHandoff,
    StepUpAction,
    StepUpChallenge,
    StepUpError,
    StepUpRateLimitedError,
    bind_browser,
    browser_secret_from,
    is_app_redirect,
    step_up_cookies_secure,
)
from omnigent.server.webauthn_service import WebAuthnError
from omnigent.stores.approval_store import DurationKind, ScopeType


class ReauthBeginRequest(BaseModel):
    """Body of ``POST /auth/reauth/begin``: the action to re-authenticate for.

    :param request_id: The approval request, for ``purpose: "approval"``, with the grant
        options below. The proof works for exactly these.
    :param redirect_uri: The ``omnigent://`` link of the mobile app that will open the page in
        a browser tab. Needs the S256 PKCE challenge below.
    """

    model_config = ConfigDict(extra="forbid")

    purpose: Literal["approval", "passkey_enrol"]
    request_id: str | None = Field(default=None, min_length=1, max_length=128)
    duration: DurationKind = "once"
    scope: ScopeType = "session"
    target_pattern: str | None = Field(default=None, min_length=1, max_length=512)
    redirect_uri: str | None = Field(default=None, max_length=512)
    code_challenge: str | None = Field(default=None, max_length=128)
    code_challenge_method: str | None = Field(default=None, max_length=16)


class ReauthOpenRequest(BaseModel):
    """Body of ``POST /auth/reauth/open``."""

    model_config = ConfigDict(extra="forbid")

    challenge_id: str = Field(min_length=1, max_length=128)


class ReauthFinishRequest(BaseModel):
    """Body of ``POST /auth/reauth/finish``: one of the two, or neither after an SSO sign-in."""

    model_config = ConfigDict(extra="forbid")

    challenge_id: str = Field(min_length=1, max_length=128)
    credential: dict[str, Any] | None = None
    password: str | None = Field(default=None, min_length=1, max_length=1024)


class ReauthExchangeRequest(BaseModel):
    """Body of ``POST /auth/reauth/exchange``."""

    model_config = ConfigDict(extra="forbid")

    code: str = Field(min_length=1, max_length=128)
    code_verifier: str | None = Field(default=None, max_length=128)


def _refuse(exc: StepUpError) -> NoReturn:
    if isinstance(exc, StepUpRateLimitedError):
        raise HTTPException(
            status_code=429,
            detail=str(exc),
            headers={"Retry-After": str(PASSWORD_WINDOW_SECONDS)},
        ) from exc
    raise HTTPException(status_code=403, detail=str(exc)) from exc


def create_reauth_router(
    broker: ApprovalBroker,
    *,
    enabled: Callable[[], bool],
    auth_provider: AuthProvider | None = None,
) -> APIRouter:
    """Build the ``/auth/reauth`` router, gated by *enabled* (404 when off)."""
    step_up = broker.step_up
    cookies_secure = step_up_cookies_secure(auth_provider)

    async def require_enabled() -> None:
        if not enabled():
            raise HTTPException(status_code=404, detail="not found")

    router = APIRouter(
        prefix="/reauth",
        dependencies=[
            Depends(require_enabled),
            Depends(require_json_content_type),
            Depends(require_trusted_origin),
        ],
    )

    def _human(request: Request) -> None:
        """Refuse an agent's runner credentials on every step."""
        require_human_caller(request, auth_provider, action="Re-authenticating")

    def _owner(request: Request) -> str:
        user_id = require_user(request, auth_provider)
        _human(request)
        return user_id if user_id is not None else RESERVED_USER_LOCAL

    def _handoff(body: ReauthBeginRequest) -> AppHandoff | None:
        if body.redirect_uri is None and body.code_challenge is None:
            return None
        if not is_app_redirect(body.redirect_uri):
            raise HTTPException(
                status_code=400, detail="redirect_uri must be the app's omnigent:// link"
            )
        if not is_s256_challenge(body.code_challenge, body.code_challenge_method):
            raise HTTPException(
                status_code=400, detail="An app link requires an S256 code_challenge"
            )
        assert body.redirect_uri is not None and body.code_challenge is not None
        return AppHandoff(redirect_uri=body.redirect_uri, code_challenge=body.code_challenge)

    async def _action(owner: str, body: ReauthBeginRequest) -> StepUpAction:
        if body.purpose == "passkey_enrol":
            try:
                step_up.require_passkeys_allowed()
            except StepUpError as exc:
                _refuse(exc)
            return PASSKEY_ENROL_ACTION
        if body.request_id is None:
            raise HTTPException(status_code=400, detail="An approval needs its request_id")
        try:
            return await asyncio.to_thread(
                broker.approval_action,
                request_id=body.request_id,
                user_id=owner,
                duration=body.duration,
                scope=body.scope,
                target_pattern=body.target_pattern,
            )
        except ApprovalNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ApprovalConflictError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
        except ApprovalInvalidInputError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    def _webauthn_origin(request: Request) -> tuple[str, str] | None:
        """The origin a passkey must sign for; ``None`` where passkeys can't work (plain HTTP)."""
        try:
            return broker.webauthn.resolve_origin_and_rp_id(
                request_origin=request.headers.get("origin"),
                request_base_url=str(request.base_url),
            )
        except WebAuthnError:
            return None

    def _challenge_json(request: Request, challenge: StepUpChallenge) -> dict[str, Any]:
        base_path = getattr(request.app.state, "base_path", "")
        payload: dict[str, Any] = {
            "challenge_id": challenge.challenge_id,
            "expires_in": CHALLENGE_TTL_SECONDS,
            "methods": challenge.methods,
        }
        if challenge.passkey_options is not None:
            payload["options"] = challenge.passkey_options
        if "oidc" in challenge.methods:
            payload["login_url"] = (
                f"{base_path}/auth/login?reauth_challenge={challenge.challenge_id}"
            )
        return payload

    @router.post("/begin")
    async def begin(
        request: Request, response: Response, body: ReauthBeginRequest
    ) -> dict[str, Any]:
        """Issue a challenge bound to the signed-in user, one exact action and this browser."""
        owner = _owner(request)
        handoff = _handoff(body)
        action = await _action(owner, body)
        response.headers.update(NO_STORE_HEADERS)
        try:
            challenge = await asyncio.to_thread(
                step_up.begin,
                user_id=owner,
                action=action,
                browser_secret=(
                    bind_browser(request, response, secure=cookies_secure)
                    if handoff is None
                    else None
                ),
                webauthn=_webauthn_origin(request),
                handoff=handoff,
            )
        except StepUpError as exc:
            _refuse(exc)
        if handoff is None:
            return _challenge_json(request, challenge)
        # The tab gets everything else from ``open``, which binds the challenge to it.
        base_path = getattr(request.app.state, "base_path", "")
        return {
            "challenge_id": challenge.challenge_id,
            "expires_in": CHALLENGE_TTL_SECONDS,
            "url": f"{base_path}{REAUTH_PAGE_PATH}?challenge={challenge.challenge_id}",
        }

    @router.post("/open")
    async def open_in_tab(
        request: Request, response: Response, body: ReauthOpenRequest
    ) -> dict[str, Any]:
        """Claim an app's challenge for this browser tab and say what it is for.

        Needs no session, since the app's sign-in isn't in the system browser: the challenge
        id is the secret, and only the first browser to open it can go on.
        """
        _human(request)
        response.headers.update(NO_STORE_HEADERS)
        try:
            challenge = await asyncio.to_thread(
                step_up.open,
                body.challenge_id,
                bind_browser(request, response, secure=cookies_secure),
            )
        except StepUpError as exc:
            _refuse(exc)
        return {
            **_challenge_json(request, challenge),
            "user_id": challenge.user_id,
            "purpose": challenge.action.purpose,
            "action": challenge.action.summary,
            "sso_verified": challenge.sso_verified,
        }

    @router.post("/finish")
    async def finish(
        request: Request, response: Response, body: ReauthFinishRequest
    ) -> dict[str, Any]:
        """Verify the passkey, password or completed SSO sign-in, and answer with the proof."""
        _human(request)
        user_id = (
            RESERVED_USER_LOCAL if auth_provider is None else get_user_id(request, auth_provider)
        )
        response.headers.update(NO_STORE_HEADERS)
        try:
            finished = await asyncio.to_thread(
                step_up.finish,
                body.challenge_id,
                user_id=user_id,
                browser_secret=browser_secret_from(request, secure=cookies_secure),
                credential=body.credential,
                password=body.password,
            )
        except StepUpError as exc:
            _refuse(exc)
        if finished.redirect_url is not None:
            return {"redirect_url": finished.redirect_url}
        return {"proof": finished.proof, "expires_in": PROOF_TTL_SECONDS}

    @router.post("/exchange")
    async def exchange(
        request: Request, response: Response, body: ReauthExchangeRequest
    ) -> dict[str, Any]:
        """Trade the browser tab's one-time code for the proof, in the app's own session."""
        owner = _owner(request)
        response.headers.update(NO_STORE_HEADERS)
        try:
            proof = step_up.exchange(body.code, body.code_verifier, user_id=owner)
        except StepUpError as exc:
            _refuse(exc)
        return {"proof": proof}

    return router
