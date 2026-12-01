"""Routes for the approval broker (fresh re-auth step-up), grants, public key, and audit log."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from omnigent.server.approval_broker import (
    ApprovalBroker,
    ApprovalConflictError,
    ApprovalForbiddenError,
    ApprovalInvalidInputError,
    ApprovalNotFoundError,
)
from omnigent.server.auth import RESERVED_USER_LOCAL, AuthProvider
from omnigent.server.routes._auth_helpers import require_user
from omnigent.server.step_up import oidc_step_up_login_url
from omnigent.server.webauthn_service import WebAuthnError
from omnigent.stores.approval_store import (
    ApprovalAuditEvent,
    ApprovalGrant,
    DurationKind,
    ScopeType,
)


class ApprovalChallengeRequest(BaseModel):
    """Body for ``POST /v1/approvals/requests/{request_id}/challenge``."""

    model_config = ConfigDict(extra="forbid")

    duration: DurationKind = "once"
    scope: ScopeType = "session"
    target_pattern: str | None = Field(default=None, min_length=1, max_length=512)


class ApprovalApproveRequest(BaseModel):
    """Body for ``POST /v1/approvals/requests/{request_id}/approve``.

    ``challenge_id`` and ``credential`` are intentionally optional in the schema
    so an unasserted request (for example authenticated only with a runner
    token) is explicitly refused with 403 Forbidden rather than 422.
    """

    model_config = ConfigDict(extra="forbid")

    challenge_id: str | None = Field(default=None, max_length=128)
    duration: DurationKind = "once"
    scope: ScopeType = "session"
    target_pattern: str | None = Field(default=None, min_length=1, max_length=512)
    credential: dict[str, Any] | None = None
    password: str | None = Field(default=None, max_length=1024)
    step_up_id: str | None = Field(default=None, max_length=128)


class ApprovalOidcStepUpRequest(BaseModel):
    """Body for ``POST /v1/approvals/requests/{request_id}/step-up/oidc``."""

    model_config = ConfigDict(extra="forbid")

    duration: DurationKind = "once"
    scope: ScopeType = "session"
    target_pattern: str | None = Field(default=None, min_length=1, max_length=512)
    return_to: str | None = Field(default=None, max_length=2048)


class ApprovalDenyRequest(BaseModel):
    """Body for ``POST /v1/approvals/requests/{request_id}/deny``."""

    model_config = ConfigDict(extra="forbid")

    reason: str | None = Field(default=None, max_length=512)


def _grant_json(grant: ApprovalGrant) -> dict[str, Any]:
    return {
        "id": grant.id,
        "user_id": grant.user_id,
        "action_kind": grant.action_kind,
        "target_pattern": grant.target_pattern,
        "scope_type": grant.scope_type,
        "scope_value": grant.scope_value,
        "duration_kind": grant.duration_kind,
        "passkey_id": grant.passkey_id,
        "request_id": grant.request_id,
        "signed_token": grant.signed_token,
        "created_at": grant.created_at,
        "expires_at": grant.expires_at,
        "revoked_at": grant.revoked_at,
        "last_used_at": grant.last_used_at,
        "use_count": grant.use_count,
    }


def _audit_json(event: ApprovalAuditEvent) -> dict[str, Any]:
    return {
        "id": event.id,
        "event_type": event.event_type,
        "request_id": event.request_id,
        "grant_id": event.grant_id,
        "action_kind": event.action_kind,
        "target": event.target,
        "session_id": event.session_id,
        "host_id": event.host_id,
        "harness": event.harness,
        "detail": event.detail,
        "created_at": event.created_at,
    }


def create_approvals_router(
    broker: ApprovalBroker,
    *,
    enabled: Callable[[], bool],
    auth_provider: AuthProvider | None = None,
) -> APIRouter:
    """Build the ``/v1/approvals`` router, gated by *enabled* (404 when off)."""

    def _owner(request: Request) -> str:
        user_id = require_user(request, auth_provider)
        return user_id if user_id is not None else RESERVED_USER_LOCAL

    async def require_enabled() -> None:
        if not enabled():
            raise HTTPException(status_code=404, detail="not found")

    router = APIRouter(dependencies=[Depends(require_enabled)])

    @router.get("/approvals/public-key")
    async def get_public_key() -> dict[str, Any]:
        """Return the Ed25519 public key used to verify signed approval grants."""
        return {
            "alg": "EdDSA",
            "kid": broker.signer.kid,
            "keys": [broker.signer.public_jwk()],
            "public_key_pem": broker.signer.public_pem(),
        }

    @router.get("/approvals/requests")
    async def list_pending_requests(request: Request) -> dict[str, Any]:
        """List pending approval requests for the caller's Inbox, with their step-up methods."""
        owner = _owner(request)
        pending = broker.list_pending(owner)
        methods = await asyncio.to_thread(broker.step_up_methods, owner) if pending else []
        return {
            "data": [{**req.to_dict(), "step_up_methods": methods} for req in pending],
            "step_up_methods": methods,
        }

    @router.post("/approvals/requests/{request_id}/challenge")
    async def create_approval_challenge(
        request: Request,
        request_id: str,
        body: ApprovalChallengeRequest,
    ) -> dict[str, Any]:
        """Issue a WebAuthn challenge bound to *request_id* and the selected grant options."""
        owner = _owner(request)
        try:
            origin, rp_id = broker.webauthn.resolve_origin_and_rp_id(
                request_origin=request.headers.get("origin"),
                request_base_url=str(request.base_url),
            )
            return await asyncio.to_thread(
                broker.begin_approve_challenge,
                request_id=request_id,
                user_id=owner,
                duration=body.duration,
                scope=body.scope,
                target_pattern=body.target_pattern,
                origin=origin,
                rp_id=rp_id,
            )
        except ApprovalNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ApprovalConflictError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
        except ApprovalForbiddenError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except (ApprovalInvalidInputError, WebAuthnError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/approvals/requests/{request_id}/step-up/oidc")
    async def begin_oidc_step_up(
        request: Request,
        request_id: str,
        body: ApprovalOidcStepUpRequest,
    ) -> dict[str, Any]:
        """Start a fresh OIDC re-authentication bound to *request_id* and the grant options."""
        owner = _owner(request)
        try:
            ticket = await asyncio.to_thread(
                broker.begin_oidc_step_up,
                request_id=request_id,
                user_id=owner,
                duration=body.duration,
                scope=body.scope,
                target_pattern=body.target_pattern,
            )
        except ApprovalNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ApprovalConflictError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
        except ApprovalForbiddenError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ApprovalInvalidInputError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "step_up_id": ticket.id,
            "login_url": oidc_step_up_login_url(
                base_path=getattr(request.app.state, "base_path", ""),
                ticket_id=ticket.id,
                return_to=body.return_to,
            ),
        }

    @router.post("/approvals/requests/{request_id}/approve")
    async def approve_request(
        request: Request,
        request_id: str,
        body: ApprovalApproveRequest,
    ) -> dict[str, Any]:
        """Approve a pending request with a fresh card-bound re-authentication; mint a grant."""
        owner = _owner(request)
        try:
            grant = await asyncio.to_thread(
                broker.complete_approve,
                request_id=request_id,
                user_id=owner,
                challenge_id=body.challenge_id,
                duration=body.duration,
                scope=body.scope,
                target_pattern=body.target_pattern,
                credential=body.credential,
                password=body.password,
                step_up_id=body.step_up_id,
            )
        except ApprovalNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ApprovalConflictError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
        except ApprovalForbiddenError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ApprovalInvalidInputError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "request_id": request_id,
            "status": "approved",
            "grant": _grant_json(grant),
        }

    @router.post("/approvals/requests/{request_id}/deny")
    async def deny_request(
        request: Request,
        request_id: str,
        body: ApprovalDenyRequest | None = None,
    ) -> dict[str, Any]:
        """Deny a pending approval request; requires no passkey assertion."""
        owner = _owner(request)
        try:
            await asyncio.to_thread(
                broker.deny,
                request_id=request_id,
                user_id=owner,
                reason=body.reason if body is not None else None,
            )
        except ApprovalNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ApprovalConflictError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
        return {"request_id": request_id, "status": "denied"}

    @router.get("/approvals/grants")
    async def list_grants(request: Request) -> dict[str, Any]:
        """List the caller's live (unrevoked, unexpired) reusable grants."""
        owner = _owner(request)
        grants = await asyncio.to_thread(broker.list_live_grants, owner)
        return {"data": [_grant_json(grant) for grant in grants]}

    @router.delete("/approvals/grants/{grant_id}")
    async def revoke_grant(request: Request, grant_id: str) -> dict[str, Any]:
        """Revoke one grant immediately; requires no passkey assertion."""
        owner = _owner(request)
        try:
            revoked = await asyncio.to_thread(broker.revoke_grant, grant_id, owner)
        except ApprovalNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"grant": _grant_json(revoked)}

    @router.delete("/approvals/grants")
    async def revoke_all_grants(request: Request) -> dict[str, Any]:
        """Revoke all live grants belonging to the caller immediately."""
        owner = _owner(request)
        count = await asyncio.to_thread(broker.revoke_all_grants, owner)
        return {"revoked_count": count}

    @router.get("/approvals/audit")
    async def list_audit_events(
        request: Request,
        limit: int = Query(default=50, ge=1, le=200),
    ) -> dict[str, Any]:
        """List recent approval broker audit events for the caller."""
        owner = _owner(request)
        events = await asyncio.to_thread(broker.list_audit_events, owner, limit=limit)
        return {"data": [_audit_json(event) for event in events]}

    return router
