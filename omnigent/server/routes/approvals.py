"""Routes for the approval broker (fresh re-auth step-up), grants, public key, and audit log."""

from __future__ import annotations

import asyncio
import json
import shlex
from collections.abc import Callable
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from omnigent.db.db_models import InvalidUuidError, uuid_to_bytes
from omnigent.errors import OmnigentError
from omnigent.server.approval_broker import (
    ApprovalBroker,
    ApprovalConflictError,
    ApprovalForbiddenError,
    ApprovalInvalidInputError,
    ApprovalNotFoundError,
)
from omnigent.server.approval_matching import (
    EGRESS_ACTION_KIND,
    EGRESS_EXACT_ONLY_KEY,
    canonical_egress_target,
)
from omnigent.server.auth import RESERVED_USER_LOCAL, AuthProvider
from omnigent.server.routes._auth_helpers import (
    is_session_owner,
    require_human_caller,
    require_user,
)
from omnigent.server.step_up import (
    bind_browser,
    browser_secret_from,
    oidc_step_up_login_url,
    step_up_cookies_secure,
)
from omnigent.server.webauthn_service import WebAuthnError
from omnigent.stores import ConversationStore
from omnigent.stores.approval_store import (
    ApprovalAuditEvent,
    ApprovalGrant,
    DurationKind,
    ScopeType,
)
from omnigent.stores.host_store import Host, HostStore
from omnigent.stores.permission_store import PermissionStore

OSUDO_TOKEN_HEADER = "X-Omnigent-Osudo-Token"
OSUDO_HOST_ID_HEADER = "X-Omnigent-Host-Id"
_MAX_SUDO_CONSTRAINTS_BYTES = 4096


class ApprovalRiskWarning(BaseModel):
    """Structured security warning attached to a pending approval card."""

    model_config = ConfigDict(extra="forbid")

    code: str = Field(min_length=1, max_length=64)
    severity: Literal["warning", "high"] = "warning"
    message: str = Field(min_length=1, max_length=512)
    path: str | None = Field(default=None, max_length=1024)


class ApprovalSubmitRequest(BaseModel):
    """Body for ``POST /v1/approvals/requests`` (used by ``omnigent-sudo-gate``)."""

    model_config = ConfigDict(extra="forbid")

    action_kind: Literal["sudo"] = "sudo"
    argv: list[str] = Field(min_length=1, max_length=256)
    cwd: str = Field(min_length=1, max_length=2048)
    session_id: str | None = Field(default=None, max_length=128)
    session_attribution_verified: bool = False
    host_id: str | None = Field(default=None, max_length=128)
    harness: str | None = Field(default=None, max_length=64)
    reason: str = Field(default="Sudo command execution", max_length=512)
    run_as_uid: int = Field(default=0, ge=0, le=0)
    run_as_gid: int = Field(default=0, ge=0, le=0)
    caller_uid: int | None = Field(default=None, ge=0)
    caller_pid: int | None = Field(default=None, ge=1)
    unattributed: bool = False
    request_nonce: str | None = Field(default=None, min_length=16, max_length=128)
    argv0_sha256: str | None = Field(default=None, min_length=64, max_length=64)
    risk_warnings: list[ApprovalRiskWarning] = Field(default_factory=list, max_length=32)
    timeout_seconds: float | None = Field(default=None, gt=0, le=600)


class EgressApprovalSubmitRequest(BaseModel):
    """Body for ``POST /v1/approvals/egress-requests``, sent by a session's egress proxy."""

    model_config = ConfigDict(extra="forbid")

    method: str = Field(min_length=1, max_length=16)
    host: str = Field(min_length=1, max_length=253)
    path: str = Field(default="/", max_length=2048)
    session_id: str = Field(min_length=1, max_length=128)
    host_id: str | None = Field(default=None, max_length=128)
    harness: str | None = Field(default=None, max_length=64)
    timeout_seconds: float | None = Field(default=None, gt=0, le=600)


class ApprovalCancelRequest(BaseModel):
    """Body for ``POST /v1/approvals/requests/{request_id}/cancel``."""

    model_config = ConfigDict(extra="forbid")

    reason: str | None = Field(default=None, max_length=512)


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
    payload: dict[str, Any] = {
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
    if grant.exec_constraints is not None:
        payload["exec_constraints"] = grant.exec_constraints
    return payload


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
    host_store: HostStore | None = None,
    conversation_store: ConversationStore | None = None,
    permission_store: PermissionStore | None = None,
    egress_enabled: Callable[[], bool] | None = None,
) -> APIRouter:
    """Build the ``/v1/approvals`` router, gated by *enabled* (404 when off).

    :param egress_enabled: Whether sandboxed egress may ask the owner (the ``egress_ask_owner``
        feature). Off or absent: the egress submit route answers 404, as if it did not exist.
    """

    def _owner(request: Request) -> str:
        user_id = require_user(request, auth_provider)
        return user_id if user_id is not None else RESERVED_USER_LOCAL

    def _human_owner(request: Request, action: str) -> str:
        """The signed-in owner, refusing an agent's runner credentials (see #2456 F1)."""
        owner = _owner(request)
        require_human_caller(request, auth_provider, action=action)
        return owner

    async def _resolve_osudo_caller(request: Request) -> tuple[str, str | None, bool]:
        """Authenticate an enforcement-point caller via ``osudo`` token or owner auth.

        Returns ``(user_id, host_id, via_osudo_token)``. When ``X-Omnigent-Osudo-Token``
        is supplied, it is validated strictly against ``hosts.osudo_token_hash`` and
        determines both ``user_id`` and ``host_id`` authoritatively.
        """
        osudo_token = request.headers.get(OSUDO_TOKEN_HEADER)
        if osudo_token is not None:
            raw_host_id = (request.headers.get(OSUDO_HOST_ID_HEADER) or "").strip()
            if not raw_host_id or host_store is None:
                raise HTTPException(status_code=401, detail="Invalid osudo host token")
            host: Host | None = await asyncio.to_thread(
                host_store.resolve_osudo_token, raw_host_id, osudo_token
            )
            if host is None:
                raise HTTPException(status_code=401, detail="Invalid osudo host token")
            return host.user_id, host.host_id, True
        return _owner(request), None, False

    async def _host_names_for(owner: str, host_ids: set[str]) -> dict[str, str]:
        """Map each of *owner*'s *host_ids* to its human-readable host name.

        Hosts the owner does not hold (or that were never registered) are left
        out, so a card falls back to the raw id instead of leaking another
        user's host name.
        """
        if host_store is None or not host_ids:
            return {}
        hosts = await asyncio.to_thread(host_store.list_hosts, owner)
        by_id = {host.host_id: host.name for host in hosts}
        names: dict[str, str] = {}
        for host_id in host_ids:
            try:
                canonical = uuid_to_bytes(host_id).hex()
            except InvalidUuidError:
                canonical = host_id
            name = by_id.get(host_id) or by_id.get(canonical)
            if name:
                names[host_id] = name
        return names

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

    @router.post("/approvals/requests")
    async def submit_approval_request(
        request: Request,
        body: ApprovalSubmitRequest,
    ) -> JSONResponse:
        """Submit a ``sudo`` approval request for proxy-safe long-poll resolution."""
        owner, token_host_id, via_osudo = await _resolve_osudo_caller(request)

        if via_osudo:
            assert token_host_id is not None
            resolved_host_id = token_host_id
        else:
            raw_host_id = (body.host_id or "").strip()
            if not raw_host_id:
                raise HTTPException(
                    status_code=400, detail="host_id is required for sudo requests"
                )
            try:
                resolved_host_id = uuid_to_bytes(raw_host_id).hex()
            except InvalidUuidError:
                resolved_host_id = raw_host_id
            if host_store is not None:
                existing_host = await asyncio.to_thread(host_store.get_host, resolved_host_id)
                if existing_host is not None and existing_host.user_id != owner:
                    raise HTTPException(status_code=403, detail="Host does not belong to caller")

        if any("\x00" in arg for arg in body.argv) or not body.argv[0].startswith("/"):
            raise HTTPException(
                status_code=400,
                detail="argv[0] must be an absolute path and arguments must not contain NUL bytes",
            )
        if "\x00" in body.cwd or not body.cwd.startswith("/"):
            raise HTTPException(
                status_code=400,
                detail="cwd must be an absolute path without NUL bytes",
            )
        serialized_size = len(
            json.dumps({"argv": body.argv, "cwd": body.cwd}, separators=(",", ":")).encode("utf-8")
        )
        if serialized_size > _MAX_SUDO_CONSTRAINTS_BYTES:
            raise HTTPException(
                status_code=400,
                detail=f"Serialized argv + cwd exceeds {_MAX_SUDO_CONSTRAINTS_BYTES} bytes",
            )

        target = shlex.join(body.argv)
        if len(target) > 512:
            raise HTTPException(
                status_code=400,
                detail="Formatted command target exceeds 512 characters",
            )

        session_id = body.session_id
        if body.unattributed:
            session_id = None
        elif session_id is not None and conversation_store is not None:
            conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
            if conv is None:
                raise HTTPException(status_code=403, detail="Session not found for caller")
            if not await asyncio.to_thread(
                is_session_owner,
                owner,
                conv,
                auth_provider=auth_provider,
                permission_store=permission_store,
            ):
                raise HTTPException(
                    status_code=403, detail="Session does not belong to host owner"
                )
            if conv.host_id is not None:
                try:
                    conv_host_hex = uuid_to_bytes(conv.host_id).hex()
                except InvalidUuidError:
                    conv_host_hex = conv.host_id
                if conv_host_hex != resolved_host_id:
                    raise HTTPException(
                        status_code=403,
                        detail="Session is bound to a different host",
                    )

        exec_constraints: dict[str, Any] = {
            "hid": resolved_host_id,
            "argv": list(body.argv),
            "cwd": body.cwd,
            "ruid": body.run_as_uid,
            "rgid": body.run_as_gid,
        }
        if body.caller_uid is not None:
            exec_constraints["cuid"] = body.caller_uid
        if body.request_nonce is not None:
            exec_constraints["nonce"] = body.request_nonce
        if body.argv0_sha256 is not None:
            exec_constraints["argv0_sha256"] = body.argv0_sha256

        warnings_dicts: list[dict[str, str]] = []
        for warning in body.risk_warnings:
            entry: dict[str, str] = {
                "code": warning.code,
                "severity": warning.severity,
                "message": warning.message,
            }
            if warning.path is not None:
                entry["path"] = warning.path
            warnings_dicts.append(entry)

        preview = json.dumps({"argv": body.argv, "cwd": body.cwd}, separators=(",", ":"))
        attribution_verified = bool(
            body.session_attribution_verified and not body.unattributed and session_id is not None
        )
        try:
            pending, immediate = await broker.submit_request(
                user_id=owner,
                action_kind=body.action_kind,
                target=target,
                session_id=session_id,
                session_attribution_verified=attribution_verified,
                host_id=resolved_host_id,
                harness=body.harness,
                reason=body.reason,
                arguments_preview=preview,
                exec_constraints=exec_constraints,
                risk_warnings=warnings_dicts,
                caller_uid=body.caller_uid,
                caller_pid=body.caller_pid,
                unattributed=body.unattributed,
                timeout_seconds=body.timeout_seconds,
            )
        except ApprovalConflictError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc

        if immediate is not None:
            return JSONResponse(
                status_code=200,
                content={
                    "request_id": None,
                    "status": immediate.status,
                    "approved": immediate.approved,
                    "reason": immediate.reason,
                    "grant": _grant_json(immediate.grant) if immediate.grant is not None else None,
                },
            )

        assert pending is not None
        return JSONResponse(
            status_code=202,
            content={
                "request_id": pending.id,
                "status": "pending",
                "approved": False,
                "expires_at": pending.expires_at,
                "grant": None,
            },
        )

    @router.post("/approvals/egress-requests")
    async def submit_egress_approval_request(
        request: Request,
        body: EgressApprovalSubmitRequest,
    ) -> JSONResponse:
        """Ask the owner whether a sandboxed session may make one egress request.

        Sent by the session's egress proxy with the owner's runner credentials. The session must
        exist, belong to the caller and, when bound to a host, be bound to the host named here:
        the broker treats the session id as verified for every non-``sudo`` kind, so this route
        checks it. A live matching grant answers at once; otherwise a card is raised. Submitting
        never creates a grant: only a step-up approval does.
        """
        if egress_enabled is None or not egress_enabled():
            raise HTTPException(status_code=404, detail="not found")
        owner = _owner(request)
        if conversation_store is None:
            raise HTTPException(status_code=403, detail="Session not found for caller")
        try:
            conv = await asyncio.to_thread(conversation_store.get_conversation, body.session_id)
        except OmnigentError:
            conv = None  # a missing and a foreign session answer alike
        if conv is None or not await asyncio.to_thread(
            is_session_owner,
            owner,
            conv,
            auth_provider=auth_provider,
            permission_store=permission_store,
        ):
            raise HTTPException(status_code=403, detail="Session not found for caller")

        def _hex(host_id: str) -> str:
            try:
                return uuid_to_bytes(host_id).hex()
            except InvalidUuidError:
                return host_id

        resolved_host_id: str | None = None
        if conv.host_id is not None:
            if not body.host_id or _hex(body.host_id) != _hex(conv.host_id):
                raise HTTPException(status_code=403, detail="Session is bound to a different host")
            resolved_host_id = _hex(conv.host_id)
            if host_store is not None:
                existing_host = await asyncio.to_thread(host_store.get_host, resolved_host_id)
                if existing_host is not None and existing_host.user_id != owner:
                    raise HTTPException(status_code=403, detail="Host does not belong to caller")
        elif body.host_id:
            raise HTTPException(status_code=403, detail="Session is not bound to a host")

        try:
            egress = canonical_egress_target(body.method, body.host, body.path)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        try:
            pending, immediate = await broker.submit_request(
                user_id=owner,
                action_kind=EGRESS_ACTION_KIND,
                target=egress.target,
                session_id=body.session_id,
                session_attribution_verified=True,
                host_id=resolved_host_id,
                harness=body.harness,
                reason="Network request outside the session's egress rules",
                arguments_preview=egress.target,
                exec_constraints={EGRESS_EXACT_ONLY_KEY: egress.exact_only},
                timeout_seconds=body.timeout_seconds,
            )
        except ApprovalConflictError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc

        if immediate is not None:
            return JSONResponse(
                status_code=200,
                content={
                    "request_id": None,
                    "status": immediate.status,
                    "approved": immediate.approved,
                    "reason": immediate.reason,
                    "target": egress.target,
                },
            )
        assert pending is not None
        return JSONResponse(
            status_code=202,
            content={
                "request_id": pending.id,
                "status": "pending",
                "approved": False,
                "expires_at": pending.expires_at,
                "target": egress.target,
            },
        )

    @router.get("/approvals/requests/{request_id}/wait")
    async def wait_for_approval_request(
        request: Request,
        request_id: str,
        timeout: float = Query(default=25.0, ge=0.1, le=30.0),
    ) -> dict[str, Any]:
        """Long-poll a pending approval request until resolved or *timeout* elapses."""
        owner, token_host_id, _ = await _resolve_osudo_caller(request)
        try:
            state, decision = await broker.wait_for_request(
                request_id=request_id,
                user_id=owner,
                host_id=token_host_id,
                timeout_seconds=timeout,
            )
        except ApprovalNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {
            "request_id": request_id,
            "status": state,
            "approved": bool(decision.approved) if decision is not None else False,
            "reason": decision.reason if decision is not None else "",
            "grant": (
                _grant_json(decision.grant)
                if decision is not None and decision.grant is not None
                else None
            ),
        }

    @router.post("/approvals/requests/{request_id}/cancel")
    async def cancel_approval_request(
        request: Request,
        request_id: str,
        body: ApprovalCancelRequest | None = None,
    ) -> dict[str, Any]:
        """Cancel a pending approval request so stale Inbox cards clear immediately."""
        owner, token_host_id, _ = await _resolve_osudo_caller(request)
        try:
            cancelled = await asyncio.to_thread(
                broker.cancel_request,
                request_id=request_id,
                user_id=owner,
                host_id=token_host_id,
                reason=body.reason if body is not None else None,
            )
        except ApprovalNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"request_id": request_id, "status": "cancelled", "cancelled": cancelled}

    @router.get("/approvals/requests")
    async def list_pending_requests(request: Request) -> dict[str, Any]:
        """List pending approval requests for the caller's Inbox, with their step-up methods."""
        owner = _owner(request)
        pending = broker.list_pending(owner)
        host_names = await _host_names_for(
            owner, {req.host_id for req in pending if req.host_id is not None}
        )
        methods = await asyncio.to_thread(broker.step_up_methods, owner) if pending else []
        cards = []
        for req in pending:
            card = {**req.to_dict(), "step_up_methods": methods}
            host_name = host_names.get(req.host_id) if req.host_id else None
            if host_name:
                card["host_name"] = host_name
            cards.append(card)
        return {"data": cards, "step_up_methods": methods}

    @router.post("/approvals/requests/{request_id}/challenge")
    async def create_approval_challenge(
        request: Request,
        request_id: str,
        body: ApprovalChallengeRequest,
    ) -> dict[str, Any]:
        """Issue a WebAuthn challenge bound to *request_id* and the selected grant options."""
        owner = _human_owner(request, "Approving a privileged request")
        try:
            broker.require_passkeys_allowed()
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
        response: Response,
        request_id: str,
        body: ApprovalOidcStepUpRequest,
    ) -> dict[str, Any]:
        """Start a fresh OIDC re-authentication bound to the card, its options and this browser."""
        owner = _human_owner(request, "Approving a privileged request")
        browser_secret = bind_browser(
            request, response, secure=step_up_cookies_secure(auth_provider)
        )
        try:
            ticket = await asyncio.to_thread(
                broker.begin_oidc_step_up,
                request_id=request_id,
                user_id=owner,
                duration=body.duration,
                scope=body.scope,
                target_pattern=body.target_pattern,
                browser_secret=browser_secret,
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
        owner = _human_owner(request, "Approving a privileged request")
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
                browser_secret=browser_secret_from(
                    request, secure=step_up_cookies_secure(auth_provider)
                ),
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
