"""Routes for WebAuthn passkey enrolment, listing, and removal."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from omnigent.server.accounts_store import SqlAlchemyAccountStore
from omnigent.server.approval_broker import ApprovalBroker
from omnigent.server.auth import RESERVED_USER_LOCAL, AuthProvider
from omnigent.server.routes._auth_helpers import require_human_caller, require_user
from omnigent.server.step_up import PASSKEY_ENROL_ACTION, StepUpError
from omnigent.server.webauthn_service import WebAuthnError
from omnigent.stores.approval_store import DuplicatePasskeyError, UserPasskey


class BeginPasskeyEnrolRequest(BaseModel):
    """Body for ``POST /v1/passkeys/enrol/begin``.

    :param reauth_proof: The single-use proof ``/auth/reauth/finish`` returned for enrolling.
    :param enrolment_code: Enrols the first passkey of an account without a password.
    """

    model_config = ConfigDict(extra="forbid")

    name: str = Field(default="Passkey", min_length=1, max_length=128)
    reauth_proof: str | None = Field(default=None, max_length=128)
    enrolment_code: str | None = Field(default=None, max_length=256)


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
            broker.step_up.require_passkeys_allowed()
        except StepUpError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc

    router = APIRouter(dependencies=[Depends(require_enabled)])

    async def _password_hash_for(user_id: str) -> str | None:
        if account_store is None:
            return None
        return await asyncio.to_thread(account_store.get_password_hash, user_id)

    @router.get("/passkeys")
    async def list_passkeys(request: Request) -> dict[str, Any]:
        """List the caller's enrolled passkeys and required first-enrolment proof method."""
        owner = _owner(request)
        passkeys = await asyncio.to_thread(broker.store.list_passkeys, owner)
        password_hash = await _password_hash_for(owner)
        methods = await asyncio.to_thread(broker.step_up.methods, owner)
        return {
            "data": [_passkey_json(pk) for pk in passkeys],
            "first_enrolment_method": "password"
            if password_hash is not None
            else "enrolment_code",
            "additional_password_allowed": password_hash is not None,
            "oidc_step_up_allowed": "oidc" in methods,
        }

    @router.post("/passkeys/enrol/begin")
    async def begin_passkey_enrolment(
        request: Request, body: BeginPasskeyEnrolRequest
    ) -> dict[str, Any]:
        """Verify enrolment proof and return WebAuthn registration options."""
        owner = _human_owner(request, "Enrolling a passkey")
        _require_enrolment_allowed()
        existing = await asyncio.to_thread(broker.store.list_passkeys, owner)
        if body.reauth_proof:
            try:
                await asyncio.to_thread(
                    broker.step_up.consume,
                    body.reauth_proof,
                    user_id=owner,
                    action=PASSKEY_ENROL_ACTION,
                )
            except StepUpError as exc:
                raise HTTPException(status_code=403, detail=str(exc)) from exc
        elif body.enrolment_code and not existing and await _password_hash_for(owner) is None:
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
        else:
            raise HTTPException(
                status_code=403,
                detail=(
                    "Enrolling a passkey needs a fresh re-authentication, or a one-time "
                    "enrolment code for the first passkey of an account without a password"
                ),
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
