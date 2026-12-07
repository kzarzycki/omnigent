"""Routes for WebAuthn passkey enrolment, listing, and removal."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from omnigent.server.accounts_store import SqlAlchemyAccountStore
from omnigent.server.approval_broker import ApprovalBroker, ApprovalForbiddenError
from omnigent.server.auth import RESERVED_USER_LOCAL, AuthProvider
from omnigent.server.passwords import InvalidPasswordError, verify_password
from omnigent.server.routes._auth_helpers import require_human_caller, require_user
from omnigent.server.step_up import (
    StepUpError,
    bind_browser,
    browser_secret_from,
    oidc_step_up_login_url,
    passkey_enrol_binding,
    step_up_cookies_secure,
)
from omnigent.server.webauthn_service import WebAuthnError
from omnigent.stores.approval_store import DuplicatePasskeyError, UserPasskey


class BeginPasskeyEnrolRequest(BaseModel):
    """Body for ``POST /v1/passkeys/enrol/begin``."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(default="Passkey", min_length=1, max_length=128)
    password: str | None = Field(default=None, max_length=1024)
    enrolment_code: str | None = Field(default=None, max_length=256)
    proof_challenge_id: str | None = Field(default=None, max_length=128)
    proof_credential: dict[str, Any] | None = None
    step_up_id: str | None = Field(default=None, max_length=128)


class PasskeyOidcStepUpRequest(BaseModel):
    """Body for ``POST /v1/passkeys/enrol/step-up/oidc``."""

    model_config = ConfigDict(extra="forbid")

    return_to: str | None = Field(default=None, max_length=2048)


class FinishPasskeyEnrolRequest(BaseModel):
    """Body for ``POST /v1/passkeys/enrol/finish``."""

    model_config = ConfigDict(extra="forbid")

    challenge_id: str = Field(min_length=1, max_length=128)
    name: str | None = Field(default=None, min_length=1, max_length=128)
    credential: dict[str, Any]


def _passkey_json(passkey: UserPasskey) -> dict[str, Any]:
    return {
        "id": passkey.id,
        "name": passkey.name,
        "transports": passkey.transports,
        "created_at": passkey.created_at,
        "last_used_at": passkey.last_used_at,
    }


def _origin_and_rp(broker: ApprovalBroker, request: Request) -> tuple[str, str]:
    try:
        return broker.webauthn.resolve_origin_and_rp_id(
            request_origin=request.headers.get("origin"),
            request_base_url=str(request.base_url),
        )
    except WebAuthnError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def create_passkeys_router(
    broker: ApprovalBroker,
    *,
    enabled: Callable[[], bool],
    auth_provider: AuthProvider | None = None,
    account_store: SqlAlchemyAccountStore | None = None,
) -> APIRouter:
    """Build the ``/v1/passkeys`` router, gated by *enabled* (404 when off)."""

    def _owner(request: Request) -> str:
        user_id = require_user(request, auth_provider)
        return user_id if user_id is not None else RESERVED_USER_LOCAL

    def _human_owner(request: Request, action: str) -> str:
        """The signed-in owner, refusing an agent's runner credentials (see #2456 F1)."""
        owner = _owner(request)
        require_human_caller(request, auth_provider, action=action)
        return owner

    async def require_enabled() -> None:
        if not enabled():
            raise HTTPException(status_code=404, detail="not found")

    def _require_enrolment_allowed() -> None:
        """Refuse every passkey enrolment step on a server that confirms approvals by SSO only."""
        try:
            broker.require_passkeys_allowed()
        except ApprovalForbiddenError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc

    router = APIRouter(dependencies=[Depends(require_enabled)])

    async def _password_hash_for(user_id: str) -> str | None:
        if account_store is None:
            return None
        return await asyncio.to_thread(account_store.get_password_hash, user_id)

    async def _verify_account_password(password: str, password_hash: str) -> None:
        """Check *password* against *password_hash* (same path for first and later passkeys)."""
        try:
            await asyncio.to_thread(verify_password, password, password_hash)
        except InvalidPasswordError as exc:
            raise HTTPException(status_code=403, detail="Incorrect account password") from exc

    @router.get("/passkeys")
    async def list_passkeys(request: Request) -> dict[str, Any]:
        """List the caller's enrolled passkeys and required first-enrolment proof method."""
        owner = _owner(request)
        passkeys = await asyncio.to_thread(broker.store.list_passkeys, owner)
        password_hash = await _password_hash_for(owner)
        methods = await asyncio.to_thread(broker.step_up_methods, owner)
        return {
            "data": [_passkey_json(pk) for pk in passkeys],
            "first_enrolment_method": "password"
            if password_hash is not None
            else "enrolment_code",
            "additional_password_allowed": password_hash is not None,
            "oidc_step_up_allowed": "oidc" in methods,
        }

    @router.post("/passkeys/enrol/step-up/oidc")
    async def begin_passkey_oidc_step_up(
        request: Request, response: Response, body: PasskeyOidcStepUpRequest
    ) -> dict[str, Any]:
        """Start a fresh OIDC re-authentication, bound to this browser, to enrol a passkey."""
        owner = _human_owner(request, "Enrolling a passkey")
        _require_enrolment_allowed()
        if "oidc" not in await asyncio.to_thread(broker.step_up_methods, owner):
            raise HTTPException(
                status_code=403,
                detail="OIDC re-authentication is not available on this server",
            )
        try:
            ticket = broker.step_up.begin(
                user_id=owner,
                purpose="passkey_enrol",
                binding=passkey_enrol_binding(owner),
                browser_secret=bind_browser(
                    request, response, secure=step_up_cookies_secure(auth_provider)
                ),
            )
        except StepUpError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        return {
            "step_up_id": ticket.id,
            "login_url": oidc_step_up_login_url(
                base_path=getattr(request.app.state, "base_path", ""),
                ticket_id=ticket.id,
                return_to=body.return_to,
            ),
        }

    @router.post("/passkeys/enrol/proof-challenge")
    async def create_add_passkey_proof_challenge(request: Request) -> dict[str, Any]:
        """Issue a WebAuthn assertion challenge from an existing passkey before adding another."""
        owner = _human_owner(request, "Enrolling a passkey")
        _require_enrolment_allowed()
        existing = await asyncio.to_thread(broker.store.list_passkeys, owner)
        if not existing:
            raise HTTPException(
                status_code=400,
                detail="No existing passkey enrolled; use first-passkey enrolment instead",
            )
        origin, rp_id = _origin_and_rp(broker, request)
        challenge_id, options = broker.webauthn.begin_add_passkey_proof(
            user_id=owner,
            existing_passkeys=existing,
            origin=origin,
            rp_id=rp_id,
        )
        return {"challenge_id": challenge_id, "options": options}

    @router.post("/passkeys/enrol/begin")
    async def begin_passkey_enrolment(
        request: Request, body: BeginPasskeyEnrolRequest
    ) -> dict[str, Any]:
        """Verify enrolment proof and return WebAuthn registration options."""
        owner = _human_owner(request, "Enrolling a passkey")
        _require_enrolment_allowed()
        existing = await asyncio.to_thread(broker.store.list_passkeys, owner)
        if body.step_up_id:
            # Fresh OIDC re-authentication of this user, issued for passkey enrolment
            # and consumed once. Serves the first passkey and any later one, so an
            # OIDC-only account (no password) can enrol on every device.
            try:
                broker.step_up.consume(
                    body.step_up_id,
                    user_id=owner,
                    purpose="passkey_enrol",
                    binding=passkey_enrol_binding(owner),
                    browser_secret=browser_secret_from(
                        request, secure=step_up_cookies_secure(auth_provider)
                    ),
                )
            except StepUpError as exc:
                raise HTTPException(status_code=403, detail=str(exc)) from exc
        elif not existing:
            password_hash = await _password_hash_for(owner)
            if password_hash is not None:
                if not body.password:
                    raise HTTPException(
                        status_code=403,
                        detail="Current account password is required to enrol your first passkey",
                    )
                await _verify_account_password(body.password, password_hash)
            else:
                if not body.enrolment_code:
                    raise HTTPException(
                        status_code=403,
                        detail="A one-time enrolment code is required to enrol your first passkey",
                    )
                redeemed = await asyncio.to_thread(
                    broker.store.redeem_enrolment_code,
                    owner,
                    body.enrolment_code,
                    now=broker.now(),
                )
                if not redeemed:
                    raise HTTPException(
                        status_code=403,
                        detail="Enrolment code is invalid, expired, or already used",
                    )
        elif body.password:
            # Account-password step-up: lets a user on a new device (whose browser cannot
            # use their existing passkey) enrol another one. A supplied password must be
            # right; a wrong one fails closed rather than falling back to another proof.
            password_hash = await _password_hash_for(owner)
            if password_hash is None:
                raise HTTPException(
                    status_code=403,
                    detail="Account has no password; use an existing passkey to enrol another",
                )
            await _verify_account_password(body.password, password_hash)
        else:
            if not body.proof_challenge_id or not body.proof_credential:
                raise HTTPException(
                    status_code=403,
                    detail=(
                        "Your account password or an assertion from an existing passkey "
                        "is required to enrol another"
                    ),
                )
            try:
                matched, verified = broker.webauthn.verify_add_passkey_proof(
                    challenge_id=body.proof_challenge_id,
                    user_id=owner,
                    credential=body.proof_credential,
                    passkeys=existing,
                )
            except WebAuthnError as exc:
                raise HTTPException(status_code=403, detail=str(exc)) from exc
            await asyncio.to_thread(
                broker.store.record_passkey_use,
                matched.id,
                owner,
                new_sign_count=verified.new_sign_count,
                now=broker.now(),
            )

        origin, rp_id = _origin_and_rp(broker, request)
        challenge_id, options = broker.webauthn.begin_registration(
            user_id=owner,
            name=body.name.strip() or "Passkey",
            existing_passkeys=existing,
            origin=origin,
            rp_id=rp_id,
        )
        return {"challenge_id": challenge_id, "options": options}

    @router.post("/passkeys/enrol/finish")
    async def finish_passkey_enrolment(
        request: Request, body: FinishPasskeyEnrolRequest
    ) -> dict[str, Any]:
        """Verify a WebAuthn registration response and store the enrolled passkey."""
        owner = _human_owner(request, "Enrolling a passkey")
        _require_enrolment_allowed()
        try:
            verified, final_name = broker.webauthn.finish_registration(
                challenge_id=body.challenge_id,
                user_id=owner,
                credential=body.credential,
                name_override=body.name,
            )
        except WebAuthnError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc

        try:
            created = await asyncio.to_thread(
                broker.store.create_passkey,
                user_id=owner,
                credential_id_b64=verified.credential_id_b64,
                public_key=verified.public_key,
                sign_count=verified.sign_count,
                name=final_name,
                transports=verified.transports,
                aaguid=verified.aaguid,
                now=broker.now(),
            )
        except DuplicatePasskeyError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"passkey": _passkey_json(created)}

    @router.delete("/passkeys/{passkey_id}")
    async def delete_passkey(request: Request, passkey_id: str) -> dict[str, Any]:
        """Remove one of the caller's enrolled passkeys."""
        owner = _human_owner(request, "Removing a passkey")
        removed = await asyncio.to_thread(broker.store.delete_passkey, passkey_id, owner)
        if not removed:
            raise HTTPException(status_code=404, detail="Passkey not found")
        return {"id": passkey_id, "deleted": True}

    return router
