"""Hard-enforced approval broker backed by fresh re-authentication and EdDSA grants.

Enforcement points (such as the registry MCP gateway) submit requests to
:class:`ApprovalBroker`. Requests fail closed when the user has no way to
re-authenticate (no passkey, and the deployment offers neither a fresh OIDC
login nor an account password), pass immediately when covered by a live
verified grant, or park waiting for the owner's decision from the Inbox. An
approval always needs a fresh re-authentication bound to the card: a passkey
assertion, the account password, or a fresh OIDC login (see
:mod:`omnigent.server.step_up`); the session cookie alone never approves.

Stage 1 holds pending requests and WebAuthn challenges in process memory
(single server process) and relies on isolating the agent from the server's
filesystem, database, and grant signing key; see ``docs/APPROVAL_BROKER.md``.
"""

from __future__ import annotations

import asyncio
import os
import secrets
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from omnigent.server.approval_matching import (
    EGRESS_ACTION_KIND,
    EGRESS_EXACT_ONLY_KEY,
    compute_grant_expiry,
    grant_matches_request,
    validate_grant_parameters,
)
from omnigent.server.approval_signing import (
    GrantSigner,
    derive_approval_challenge,
)
from omnigent.server.passwords import InvalidPasswordError, verify_password
from omnigent.server.step_up import (
    PASSKEYS_OFF_MESSAGE,
    StepUpError,
    StepUpMethod,
    StepUpService,
    StepUpTicket,
    approval_binding,
)
from omnigent.server.webauthn_service import WebAuthnError, WebAuthnService
from omnigent.stores.approval_store import (
    ApprovalAuditEvent,
    ApprovalGrant,
    DurationKind,
    ScopeType,
    SqlAlchemyApprovalStore,
)

DEFAULT_APPROVAL_TIMEOUT_SECONDS = 300.0
APPROVAL_TIMEOUT_ENV_VAR = "OMNIGENT_APPROVAL_TIMEOUT_SECONDS"
ENROLMENT_PAGE_PATH = "/settings/passkeys"
DEFAULT_MAX_PENDING_PER_HOST = 8
_CHALLENGE_TTL_SECONDS = 120
# An agent's retry loop must not raise a new card every second after a deny.
EGRESS_DENY_MEMORY_SECONDS = 60.0
MAX_PENDING_EGRESS_PER_SESSION = 10
_MAX_CHALLENGES = 1024
_RESOLVED_STATE_TTL_SECONDS = 3600.0
_MAX_RESOLVED_STATES = 1024
_WRITABLE_RISK_CODES = frozenset(
    {
        "writable_executable",
        "non_root_executable",
        "writable_parent_dir",
        "writable_script_arg",
    }
)
_SUDO_DURABLE_CONSTRAINT_KEYS = ("hid", "argv", "cwd", "ruid", "rgid", "cuid")
# Stored in a grant's ``passkey_id`` column when the approval's fresh
# re-authentication was not a passkey assertion.
STEP_UP_PASSWORD_PROOF_ID = "step_up:password"
STEP_UP_OIDC_PROOF_ID = "step_up:oidc"

RequestState = Literal["pending", "approved", "denied", "timed_out", "cancelled"]


class ApprovalForbiddenError(Exception):
    """Raised when an approval action lacks a valid passkey assertion or authorization."""


class ApprovalNotFoundError(Exception):
    """Raised when a pending approval request or grant does not exist."""


class ApprovalConflictError(Exception):
    """Raised when an approval request has already timed out or been resolved."""

    def __init__(self, message: str, *, status_code: int = 409) -> None:
        super().__init__(message)
        self.status_code = status_code


class ApprovalInvalidInputError(ValueError):
    """Raised when requested grant options or patterns are invalid."""


def _conflict_for_state(state: RequestState) -> ApprovalConflictError:
    if state == "timed_out":
        return ApprovalConflictError("Approval request has timed out", status_code=410)
    if state == "cancelled":
        return ApprovalConflictError("Approval request is no longer pending", status_code=410)
    if state == "approved":
        return ApprovalConflictError("Approval request was already approved", status_code=409)
    if state == "denied":
        return ApprovalConflictError("Approval request was already denied", status_code=409)
    return ApprovalConflictError("Approval request is no longer pending", status_code=409)


def _resolve_future(future: asyncio.Future[ApprovalDecision], decision: ApprovalDecision) -> None:
    loop = future.get_loop()
    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        running = None
    if running is loop:
        if not future.done():
            future.set_result(decision)
    elif not loop.is_closed():
        loop.call_soon_threadsafe(
            lambda: future.set_result(decision) if not future.done() else None
        )


@dataclass(frozen=True)
class ApprovalDecision:
    """Outcome returned to an enforcement point awaiting broker resolution."""

    approved: bool
    status: Literal["approved", "granted", "denied", "timed_out", "cancelled", "no_passkey"]
    reason: str = ""
    grant: ApprovalGrant | None = None


@dataclass
class PendingApprovalRequest:
    """In-flight approval request waiting on the owner's Inbox."""

    id: str
    user_id: str
    action_kind: str
    target: str
    session_id: str | None
    host_id: str | None
    harness: str | None
    reason: str
    arguments_preview: str
    created_at: int
    expires_at: int
    future: asyncio.Future[ApprovalDecision] = field(repr=False)
    state: RequestState = "pending"
    exec_constraints: dict[str, Any] | None = None
    risk_warnings: list[dict[str, str]] = field(default_factory=list)
    caller_uid: int | None = None
    caller_pid: int | None = None
    unattributed: bool = False
    session_attribution_verified: bool = True
    grant_use_recorded: bool = False

    def has_writable_path_warning(self) -> bool:
        """Return True if any warning flags an agent-writable or non-root target path."""
        return any(warning.get("code") in _WRITABLE_RISK_CODES for warning in self.risk_warnings)

    def to_dict(self) -> dict[str, Any]:
        if self.action_kind == "sudo":
            available_scopes: list[ScopeType] = []
            if self.session_id and self.session_attribution_verified:
                available_scopes.append("session")
            if self.host_id:
                available_scopes.append("host")
            default_scope: ScopeType = (
                "session" if (self.session_id and self.session_attribution_verified) else "host"
            )
            available_durations: list[DurationKind] = (
                ["once"] if self.has_writable_path_warning() else ["once", "1h", "until_revoked"]
            )
        else:
            available_scopes = ["session"] if self.session_id else []
            if self.host_id:
                available_scopes.append("host")
            available_scopes.append("everywhere")
            default_scope = "session" if self.session_id else "everywhere"
            available_durations = ["once", "1h", "until_revoked"]
        # One `pip install` or `git fetch` makes dozens of requests, and a `sudo` command is
        # often rerun, so those cards preselect a one-hour grant where it is offered.
        default_duration: DurationKind = (
            "1h"
            if self.action_kind in (EGRESS_ACTION_KIND, "sudo") and "1h" in available_durations
            else "once"
        )
        payload: dict[str, Any] = {
            "id": self.id,
            "action_kind": self.action_kind,
            "target": self.target,
            "session_id": self.session_id,
            "host_id": self.host_id,
            "harness": self.harness,
            "reason": self.reason,
            "arguments_preview": self.arguments_preview,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "available_durations": available_durations,
            "available_scopes": available_scopes,
            "default_duration": default_duration,
            "default_scope": default_scope,
            "allow_wildcard_lasting": self.action_kind != "sudo",
        }
        if self.exec_constraints is not None:
            payload["exec_constraints"] = self.exec_constraints
        if self.risk_warnings:
            payload["risk_warnings"] = self.risk_warnings
        if self.caller_uid is not None:
            payload["caller_uid"] = self.caller_uid
        if self.caller_pid is not None:
            payload["caller_pid"] = self.caller_pid
        if self.unattributed:
            payload["unattributed"] = True
        if self.action_kind == "sudo":
            payload["session_attribution_verified"] = self.session_attribution_verified
        if self.action_kind == EGRESS_ACTION_KIND:
            payload["target_options"] = self._egress_target_options()
        return payload

    def _egress_target_options(self) -> list[dict[str, str]]:
        """The choices the card offers: this exact request, or the whole host for its method.

        Never wider than the asked method, and an exact-only request (an encoded or odd path)
        offers no wildcard because the broker would never match it.
        """
        options = [{"kind": "exact", "label": "This request", "target_pattern": self.target}]
        method, _, rest = self.target.partition(" ")
        host = rest.partition("/")[0]
        exact_only = bool((self.exec_constraints or {}).get(EGRESS_EXACT_ONLY_KEY))
        if method and host and not exact_only:
            options.append(
                {
                    "kind": "host",
                    "label": f"Any {method} to {host}",
                    "target_pattern": f"{method} {host}/*",
                }
            )
        return options


@dataclass(frozen=True)
class _PendingApprovalChallenge:
    challenge_id: str
    request_id: str
    user_id: str
    action_kind: str
    target_pattern: str
    duration: DurationKind
    scope_type: ScopeType
    scope_value: str | None
    nonce: bytes
    expected_challenge: bytes
    origin: str
    rp_id: str
    expires_at: float
    exec_constraints: dict[str, Any] | None = None


def _resolve_default_timeout() -> float:
    raw = (os.environ.get(APPROVAL_TIMEOUT_ENV_VAR) or "").strip()
    if not raw:
        return DEFAULT_APPROVAL_TIMEOUT_SECONDS
    try:
        parsed = float(raw)
    except ValueError:
        return DEFAULT_APPROVAL_TIMEOUT_SECONDS
    return parsed if parsed > 0 else DEFAULT_APPROVAL_TIMEOUT_SECONDS


class ApprovalBroker:
    """Coordinates pending hard-approval requests, passkey assertions, and signed grants."""

    def __init__(
        self,
        store: SqlAlchemyApprovalStore,
        signer: GrantSigner,
        webauthn_service: WebAuthnService,
        *,
        default_timeout_seconds: float | None = None,
        max_pending_per_host: int = DEFAULT_MAX_PENDING_PER_HOST,
        clock: Callable[[], int] | None = None,
    ) -> None:
        self.store = store
        self.signer = signer
        self.webauthn = webauthn_service
        self.default_timeout_seconds = (
            default_timeout_seconds
            if default_timeout_seconds is not None
            else _resolve_default_timeout()
        )
        self._max_pending_per_host = max(1, max_pending_per_host)
        self._clock: Callable[[], int] = clock or (lambda: int(time.time()))
        self._lock = threading.Lock()
        self._pending: dict[str, PendingApprovalRequest] = {}
        self._resolved_states: dict[str, tuple[str, RequestState, float]] = {}
        self._resolved_decisions: dict[
            str, tuple[PendingApprovalRequest, RequestState, ApprovalDecision, float]
        ] = {}
        self._challenges: dict[str, _PendingApprovalChallenge] = {}
        # (user, session, target) -> monotonic time until which a denied egress request is refused.
        self._egress_denied: dict[tuple[str, str | None, str], float] = {}
        self.step_up = StepUpService(clock=self._clock)
        self._oidc_step_up = False
        self._password_hash_lookup: Callable[[str], str | None] | None = None
        self._passkeys_allowed = True

    def now(self) -> int:
        return int(self._clock())

    def _prune_challenges_locked(self, now_mono: float) -> None:
        if len(self._challenges) > _MAX_CHALLENGES:
            self._challenges = {
                k: v for k, v in self._challenges.items() if v.expires_at > now_mono
            }

    def _record_resolved_locked(
        self,
        request_id: str,
        user_id: str,
        state: RequestState,
        *,
        req: PendingApprovalRequest | None = None,
        decision: ApprovalDecision | None = None,
    ) -> None:
        """Remember a request's final state; with a decision, keep the request for late waiters."""
        now_mono = time.monotonic()
        if len(self._resolved_states) >= _MAX_RESOLVED_STATES:
            self._resolved_states = {
                k: v for k, v in self._resolved_states.items() if v[2] > now_mono
            }
            if len(self._resolved_states) >= _MAX_RESOLVED_STATES:
                oldest_key = next(iter(self._resolved_states))
                self._resolved_states.pop(oldest_key, None)
        self._resolved_states[request_id] = (
            user_id,
            state,
            now_mono + _RESOLVED_STATE_TTL_SECONDS,
        )
        if decision is not None:
            assert req is not None, "a recorded decision needs its request"
            if len(self._resolved_decisions) >= _MAX_RESOLVED_STATES:
                self._resolved_decisions = {
                    k: v for k, v in self._resolved_decisions.items() if v[3] > now_mono
                }
                if len(self._resolved_decisions) >= _MAX_RESOLVED_STATES:
                    oldest_dec_key = next(iter(self._resolved_decisions))
                    self._resolved_decisions.pop(oldest_dec_key, None)
            self._resolved_decisions[request_id] = (
                req,
                state,
                decision,
                now_mono + _RESOLVED_STATE_TTL_SECONDS,
            )

    def _find_matching_grant(
        self,
        *,
        user_id: str,
        action_kind: str,
        target: str,
        session_id: str | None,
        host_id: str | None,
        now: int,
        exec_constraints: dict[str, Any] | None = None,
    ) -> ApprovalGrant | None:
        live = self.store.list_live_grants(user_id, action_kind=action_kind, now=now)
        for grant in live:
            if not grant_matches_request(
                grant,
                user_id=user_id,
                action_kind=action_kind,
                target=target,
                session_id=session_id,
                host_id=host_id,
                now=now,
                exec_constraints=exec_constraints,
            ):
                continue
            if not self.signer.verify_grant(grant, now=now):
                continue
            return grant
        return None

    async def request_approval(
        self,
        *,
        user_id: str,
        action_kind: str,
        target: str,
        session_id: str | None,
        host_id: str | None,
        harness: str | None,
        reason: str,
        arguments_preview: str = "",
        timeout_seconds: float | None = None,
    ) -> ApprovalDecision:
        """Gate an action: fail closed without any step-up method, pass on grant, or park."""
        now = self.now()
        methods = await asyncio.to_thread(self.step_up_methods, user_id)
        if not methods:
            await asyncio.to_thread(
                self.store.append_audit_event,
                user_id=user_id,
                event_type="no_passkey",
                action_kind=action_kind,
                target=target,
                session_id=session_id,
                host_id=host_id,
                harness=harness,
                detail={"enrolment_page": ENROLMENT_PAGE_PATH},
                now=now,
            )
            return ApprovalDecision(
                approved=False,
                status="no_passkey",
                reason=(
                    "Approval required, but no passkey is enrolled. "
                    f"Enroll a passkey in Settings -> Passkeys ({ENROLMENT_PAGE_PATH}) and retry."
                ),
            )

        matched = await asyncio.to_thread(
            self._find_matching_grant,
            user_id=user_id,
            action_kind=action_kind,
            target=target,
            session_id=session_id,
            host_id=host_id,
            now=now,
        )
        if matched is not None:
            updated = await asyncio.to_thread(
                self.store.record_grant_use,
                matched.id,
                user_id,
                consume=False,
                now=now,
            )
            await asyncio.to_thread(
                self.store.append_audit_event,
                user_id=user_id,
                event_type="grant_used",
                grant_id=matched.id,
                action_kind=action_kind,
                target=target,
                session_id=session_id,
                host_id=host_id,
                harness=harness,
                detail={
                    "target_pattern": matched.target_pattern,
                    "scope_type": matched.scope_type,
                    "scope_value": matched.scope_value,
                },
                now=now,
            )
            return ApprovalDecision(
                approved=True,
                status="granted",
                grant=updated or matched,
            )

        effective_timeout = (
            timeout_seconds if timeout_seconds is not None else self.default_timeout_seconds
        )
        loop = asyncio.get_running_loop()
        future: asyncio.Future[ApprovalDecision] = loop.create_future()
        request_id = f"apr_{uuid.uuid4().hex}"
        expires_at = now + max(1, int(effective_timeout))
        pending = PendingApprovalRequest(
            id=request_id,
            user_id=user_id,
            action_kind=action_kind,
            target=target,
            session_id=session_id,
            host_id=host_id,
            harness=harness,
            reason=reason,
            arguments_preview=arguments_preview[:1024],
            created_at=now,
            expires_at=expires_at,
            future=future,
        )
        with self._lock:
            self._pending[request_id] = pending
        await asyncio.to_thread(
            self.store.append_audit_event,
            user_id=user_id,
            event_type="request_created",
            request_id=request_id,
            action_kind=action_kind,
            target=target,
            session_id=session_id,
            host_id=host_id,
            harness=harness,
            detail={"reason": reason[:512]},
            now=now,
        )

        try:
            decision = await asyncio.wait_for(asyncio.shield(future), timeout=effective_timeout)
        except TimeoutError:
            timed_out = False
            with self._lock:
                if pending.state == "pending":
                    pending.state = "timed_out"
                    self._pending.pop(request_id, None)
                    self._record_resolved_locked(request_id, user_id, "timed_out")
                    if not future.done():
                        future.cancel()
                    timed_out = True
            if not timed_out:
                decision = await future
            else:
                timeout_now = self.now()
                await asyncio.to_thread(
                    self.store.append_audit_event,
                    user_id=user_id,
                    event_type="timed_out",
                    request_id=request_id,
                    action_kind=action_kind,
                    target=target,
                    session_id=session_id,
                    host_id=host_id,
                    harness=harness,
                    now=timeout_now,
                )
                return ApprovalDecision(
                    approved=False,
                    status="timed_out",
                    reason="Approval request timed out",
                )
        except asyncio.CancelledError:
            with self._lock:
                if pending.state == "pending":
                    pending.state = "cancelled"
                    self._pending.pop(request_id, None)
                    self._record_resolved_locked(request_id, user_id, "cancelled")
                    if not future.done():
                        future.cancel()
            raise
        finally:
            # A transitioned request stays until _settle records its decision, so a wait call
            # on it never sees "not found" (#3490).
            with self._lock:
                if self._pending.get(request_id) is pending and pending.state == "pending":
                    self._pending.pop(request_id, None)

        if decision.approved and decision.grant is not None:
            return (await self._deliver_grant(pending, user_id, decision))[1]
        return decision

    async def _deliver_grant(
        self, req: PendingApprovalRequest, user_id: str, decision: ApprovalDecision
    ) -> tuple[RequestState, ApprovalDecision]:
        """Hand an approved request's grant to a caller, recording its first use exactly once.

        The first delivery records the use (consuming a once grant) and the `grant_used`
        audit event. A later delivery of a lasting grant returns it as is; a once grant
        was spent by the first, so it is refused.
        """
        grant = decision.grant
        assert grant is not None
        with self._lock:
            first = not req.grant_use_recorded
            req.grant_use_recorded = True
        if not first:
            if grant.duration_kind == "once":
                return "denied", ApprovalDecision(
                    approved=False,
                    status="denied",
                    reason="This one-time approval was already used",
                )
            return "approved", decision
        use_now = self.now()
        consume = grant.duration_kind == "once"
        updated_grant = await asyncio.to_thread(
            self.store.record_grant_use, grant.id, user_id, consume=consume, now=use_now
        )
        await asyncio.to_thread(
            self.store.append_audit_event,
            user_id=user_id,
            event_type="grant_used",
            request_id=req.id,
            grant_id=grant.id,
            action_kind=req.action_kind,
            target=req.target,
            session_id=req.session_id,
            host_id=req.host_id,
            harness=req.harness,
            detail={"consumed": consume},
            now=use_now,
        )
        decision = ApprovalDecision(
            approved=True,
            status=decision.status,
            reason=decision.reason,
            grant=updated_grant or grant,
        )
        with self._lock:
            self._record_resolved_locked(req.id, user_id, "approved", req=req, decision=decision)
        return "approved", decision

    def _expire_stale_pending_locked(self, now: int) -> list[PendingApprovalRequest]:
        expired: list[PendingApprovalRequest] = []
        for req_id, req in list(self._pending.items()):
            if req.state == "pending" and req.expires_at <= now:
                req.state = "timed_out"
                self._pending.pop(req_id, None)
                timeout_decision = ApprovalDecision(
                    approved=False,
                    status="timed_out",
                    reason="Approval request timed out",
                )
                self._record_resolved_locked(
                    req_id,
                    req.user_id,
                    "timed_out",
                    req=req,
                    decision=timeout_decision,
                )
                expired.append(req)
        return expired

    async def submit_request(
        self,
        *,
        user_id: str,
        action_kind: str,
        target: str,
        session_id: str | None,
        session_attribution_verified: bool = False,
        host_id: str | None,
        harness: str | None,
        reason: str,
        arguments_preview: str = "",
        exec_constraints: dict[str, Any] | None = None,
        risk_warnings: list[dict[str, str]] | None = None,
        caller_uid: int | None = None,
        caller_pid: int | None = None,
        unattributed: bool = False,
        timeout_seconds: float | None = None,
    ) -> tuple[PendingApprovalRequest | None, ApprovalDecision | None]:
        """Submit an approval request for proxy-safe long-poll enforcement points.

        Returns ``(None, decision)`` immediately when the user has no step-up
        method (see :meth:`step_up_methods`) or a live verified grant already
        covers the request; otherwise registers a pending Inbox card and returns
        ``(pending, None)``.
        """
        now = self.now()
        methods = await asyncio.to_thread(self.step_up_methods, user_id)
        if not methods:
            await asyncio.to_thread(
                self.store.append_audit_event,
                user_id=user_id,
                event_type="no_passkey",
                action_kind=action_kind,
                target=target,
                session_id=session_id,
                host_id=host_id,
                harness=harness,
                detail={"enrolment_page": ENROLMENT_PAGE_PATH},
                now=now,
            )
            return (
                None,
                ApprovalDecision(
                    approved=False,
                    status="no_passkey",
                    reason=(
                        "Approval required, but no passkey is enrolled. "
                        f"Enroll a passkey in Settings -> Passkeys ({ENROLMENT_PAGE_PATH}) "
                        "and retry."
                    ),
                ),
            )

        warnings_list = list(risk_warnings or [])
        has_writable = any(w.get("code") in _WRITABLE_RISK_CODES for w in warnings_list)
        # Advisory (same-uid) session_id is display-only and never unlocks session-scoped grants.
        effective_attribution_verified = (
            bool(session_attribution_verified and not unattributed and session_id is not None)
            if action_kind == "sudo"
            else True
        )
        grant_session_id = session_id if effective_attribution_verified else None
        if not has_writable:
            matched = await asyncio.to_thread(
                self._find_matching_grant,
                user_id=user_id,
                action_kind=action_kind,
                target=target,
                session_id=grant_session_id,
                host_id=host_id,
                now=now,
                exec_constraints=exec_constraints,
            )
            if matched is not None:
                updated = await asyncio.to_thread(
                    self.store.record_grant_use,
                    matched.id,
                    user_id,
                    consume=False,
                    now=now,
                )
                await asyncio.to_thread(
                    self.store.append_audit_event,
                    user_id=user_id,
                    event_type="grant_used",
                    grant_id=matched.id,
                    action_kind=action_kind,
                    target=target,
                    session_id=session_id,
                    host_id=host_id,
                    harness=harness,
                    detail={
                        "target_pattern": matched.target_pattern,
                        "scope_type": matched.scope_type,
                        "scope_value": matched.scope_value,
                    },
                    now=now,
                )
                return (
                    None,
                    ApprovalDecision(
                        approved=True,
                        status="granted",
                        grant=updated or matched,
                    ),
                )

        if action_kind == EGRESS_ACTION_KIND:
            shared, refused = self._egress_share_or_refuse(
                user_id=user_id, session_id=session_id, target=target
            )
            if refused is not None:
                return None, refused
            if shared is not None:
                return shared, None

        effective_timeout = (
            timeout_seconds if timeout_seconds is not None else self.default_timeout_seconds
        )
        loop = asyncio.get_running_loop()
        future: asyncio.Future[ApprovalDecision] = loop.create_future()
        request_id = f"apr_{uuid.uuid4().hex}"
        expires_at = now + max(1, int(effective_timeout))
        pending = PendingApprovalRequest(
            id=request_id,
            user_id=user_id,
            action_kind=action_kind,
            target=target,
            session_id=session_id,
            host_id=host_id,
            harness=harness,
            reason=reason,
            arguments_preview=arguments_preview[:1024],
            created_at=now,
            expires_at=expires_at,
            future=future,
            exec_constraints=dict(exec_constraints) if exec_constraints is not None else None,
            risk_warnings=warnings_list,
            caller_uid=caller_uid,
            caller_pid=caller_pid,
            unattributed=unattributed,
            session_attribution_verified=effective_attribution_verified,
        )
        with self._lock:
            expired = self._expire_stale_pending_locked(now)
            if host_id is not None:
                host_pending = sum(
                    1
                    for req in self._pending.values()
                    if req.host_id == host_id and req.state == "pending" and not req.future.done()
                )
                if host_pending >= self._max_pending_per_host:
                    raise ApprovalConflictError(
                        "Too many pending approval requests for this host",
                        status_code=429,
                    )
            self._pending[request_id] = pending
        for stale in expired:
            _resolve_future(
                stale.future,
                ApprovalDecision(
                    approved=False,
                    status="timed_out",
                    reason="Approval request timed out",
                ),
            )
            await asyncio.to_thread(
                self.store.append_audit_event,
                user_id=stale.user_id,
                event_type="timed_out",
                request_id=stale.id,
                action_kind=stale.action_kind,
                target=stale.target,
                session_id=stale.session_id,
                host_id=stale.host_id,
                harness=stale.harness,
                now=now,
            )
        await asyncio.to_thread(
            self.store.append_audit_event,
            user_id=user_id,
            event_type="request_created",
            request_id=request_id,
            action_kind=action_kind,
            target=target,
            session_id=session_id,
            host_id=host_id,
            harness=harness,
            detail={
                "reason": reason[:512],
                "risk_warning_count": len(warnings_list),
                "unattributed": unattributed,
                "session_attribution_verified": effective_attribution_verified,
            },
            now=now,
        )
        return pending, None

    def _egress_share_or_refuse(
        self, *, user_id: str, session_id: str | None, target: str
    ) -> tuple[PendingApprovalRequest | None, ApprovalDecision | None]:
        """Share an identical pending egress card, or refuse a request denied moments ago."""
        now_mono = time.monotonic()
        now = self.now()
        with self._lock:
            denied_until = self._egress_denied.get((user_id, session_id, target))
            if denied_until is not None:
                if denied_until > now_mono:
                    return None, ApprovalDecision(
                        approved=False,
                        status="denied",
                        reason="Denied by owner moments ago; not asking again yet",
                    )
                self._egress_denied.pop((user_id, session_id, target), None)
            session_pending = 0
            for req in self._pending.values():
                if (
                    req.action_kind != EGRESS_ACTION_KIND
                    or req.user_id != user_id
                    or req.session_id != session_id
                    or req.state != "pending"
                    or req.future.done()
                ):
                    continue
                if req.expires_at <= now:
                    continue  # expired: swept on the next submit, never counted or shared
                if req.target == target:
                    return req, None
                session_pending += 1
        if session_pending >= MAX_PENDING_EGRESS_PER_SESSION:
            raise ApprovalConflictError(
                "Too many pending network approval requests for this session", status_code=429
            )
        return None, None

    async def wait_for_request(
        self,
        *,
        request_id: str,
        user_id: str,
        host_id: str | None = None,
        timeout_seconds: float = 25.0,
    ) -> tuple[RequestState, ApprovalDecision | None]:
        """Long-poll a submitted approval request until resolved, expired, or *timeout_seconds*."""
        now = self.now()
        settled: tuple[PendingApprovalRequest, RequestState, ApprovalDecision] | None = None
        with self._lock:
            req = self._pending.get(request_id)
            if req is not None:
                if req.user_id != user_id or (host_id is not None and req.host_id != host_id):
                    raise ApprovalNotFoundError("Pending approval request not found")
                if req.state == "pending" and req.expires_at <= now:
                    req.state = "timed_out"
                    self._pending.pop(request_id, None)
                    timeout_decision = ApprovalDecision(
                        approved=False,
                        status="timed_out",
                        reason="Approval request timed out",
                    )
                    self._record_resolved_locked(
                        request_id,
                        user_id,
                        "timed_out",
                        req=req,
                        decision=timeout_decision,
                    )
                    expired_req: PendingApprovalRequest | None = req
                else:
                    expired_req = None
            else:
                expired_req = None
                resolved = self._resolved_decisions.get(request_id)
                if resolved is not None:
                    res_req, res_state, res_decision, res_exp = resolved
                    if (
                        res_req.user_id == user_id
                        and (host_id is None or res_req.host_id == host_id)
                        and res_exp > time.monotonic()
                    ):
                        settled = (res_req, res_state, res_decision)
                if settled is None:
                    raise ApprovalNotFoundError("Pending approval request not found")

        if settled is not None:
            # A late wait (say the gate's next poll) gets the grant through the same
            # first-use bookkeeping as a waiter parked on the future (#3492).
            settled_req, settled_state, settled_decision = settled
            if settled_decision.approved and settled_decision.grant is not None:
                return await self._deliver_grant(settled_req, user_id, settled_decision)
            return settled_state, settled_decision

        if expired_req is not None:
            _resolve_future(
                expired_req.future,
                ApprovalDecision(
                    approved=False,
                    status="timed_out",
                    reason="Approval request timed out",
                ),
            )
            await asyncio.to_thread(
                self.store.append_audit_event,
                user_id=user_id,
                event_type="timed_out",
                request_id=request_id,
                action_kind=expired_req.action_kind,
                target=expired_req.target,
                session_id=expired_req.session_id,
                host_id=expired_req.host_id,
                harness=expired_req.harness,
                now=now,
            )
            return (
                "timed_out",
                ApprovalDecision(
                    approved=False,
                    status="timed_out",
                    reason="Approval request timed out",
                ),
            )

        assert req is not None
        remaining = max(0.05, float(req.expires_at - now))
        wait_budget = max(0.05, min(timeout_seconds, remaining))
        try:
            decision = await asyncio.wait_for(asyncio.shield(req.future), timeout=wait_budget)
        except TimeoutError:
            check_now = self.now()
            timed_out_now = False
            with self._lock:
                if req.state == "pending" and req.expires_at <= check_now:
                    req.state = "timed_out"
                    self._pending.pop(request_id, None)
                    timeout_decision = ApprovalDecision(
                        approved=False,
                        status="timed_out",
                        reason="Approval request timed out",
                    )
                    self._record_resolved_locked(
                        request_id,
                        user_id,
                        "timed_out",
                        req=req,
                        decision=timeout_decision,
                    )
                    timed_out_now = True
            if timed_out_now:
                _resolve_future(
                    req.future,
                    ApprovalDecision(
                        approved=False,
                        status="timed_out",
                        reason="Approval request timed out",
                    ),
                )
                await asyncio.to_thread(
                    self.store.append_audit_event,
                    user_id=user_id,
                    event_type="timed_out",
                    request_id=request_id,
                    action_kind=req.action_kind,
                    target=req.target,
                    session_id=req.session_id,
                    host_id=req.host_id,
                    harness=req.harness,
                    now=check_now,
                )
                return (
                    "timed_out",
                    ApprovalDecision(
                        approved=False,
                        status="timed_out",
                        reason="Approval request timed out",
                    ),
                )
            return "pending", None

        if decision.approved and decision.grant is not None:
            return await self._deliver_grant(req, user_id, decision)
        final_state: RequestState = (
            "approved"
            if decision.approved
            else ("cancelled" if decision.status == "cancelled" else decision.status)
            if decision.status in ("denied", "timed_out", "cancelled")
            else "denied"
        )
        return final_state, decision

    def cancel_request(
        self,
        *,
        request_id: str,
        user_id: str,
        host_id: str | None = None,
        reason: str | None = None,
    ) -> bool:
        """Cancel a pending request (for example on caller SIGINT/SIGTERM)."""
        message = (reason or "").strip() or "Cancelled by caller"
        decision = ApprovalDecision(approved=False, status="cancelled", reason=message)
        with self._lock:
            req = self._pending.get(request_id)
            if req is None:
                resolved = self._resolved_decisions.get(request_id)
                if resolved is not None:
                    res_req, _, _, res_exp = resolved
                    if (
                        res_req.user_id == user_id
                        and (host_id is None or res_req.host_id == host_id)
                        and res_exp > time.monotonic()
                    ):
                        return False
                raise ApprovalNotFoundError("Pending approval request not found")
            if req.user_id != user_id or (host_id is not None and req.host_id != host_id):
                raise ApprovalNotFoundError("Pending approval request not found")
            if req.state != "pending":
                return False
            req.state = "cancelled"
            self._pending.pop(request_id, None)
            self._record_resolved_locked(
                request_id,
                user_id,
                "cancelled",
                req=req,
                decision=decision,
            )
        now = self.now()
        self.store.append_audit_event(
            user_id=user_id,
            event_type="cancelled",
            request_id=req.id,
            action_kind=req.action_kind,
            target=req.target,
            session_id=req.session_id,
            host_id=req.host_id,
            harness=req.harness,
            detail={"reason": message[:512]},
            now=now,
        )
        _resolve_future(req.future, decision)
        return True

    def list_pending(self, user_id: str) -> list[PendingApprovalRequest]:
        """List active pending requests belonging to *user_id*, newest first."""
        now = self.now()
        with self._lock:
            expired = self._expire_stale_pending_locked(now)
            items = [
                req
                for req in self._pending.values()
                if req.user_id == user_id and req.state == "pending" and not req.future.done()
            ]
        for stale in expired:
            _resolve_future(
                stale.future,
                ApprovalDecision(
                    approved=False,
                    status="timed_out",
                    reason="Approval request timed out",
                ),
            )
        items.sort(key=lambda r: (r.created_at, r.id), reverse=True)
        return items

    def _get_pending_for_user_locked(
        self, request_id: str, user_id: str
    ) -> PendingApprovalRequest:
        now = self.now()
        req = self._pending.get(request_id)
        if req is not None:
            if req.user_id != user_id:
                raise ApprovalNotFoundError("Pending approval request not found")
            if req.state != "pending":
                raise _conflict_for_state(req.state)
            if req.expires_at <= now:
                req.state = "timed_out"
                self._pending.pop(request_id, None)
                self._record_resolved_locked(
                    request_id,
                    user_id,
                    "timed_out",
                    req=req,
                    decision=ApprovalDecision(
                        approved=False,
                        status="timed_out",
                        reason="Approval request timed out",
                    ),
                )
                raise _conflict_for_state("timed_out")
            if req.future.done():
                state: RequestState = "cancelled" if req.future.cancelled() else "timed_out"
                req.state = state
                self._pending.pop(request_id, None)
                self._record_resolved_locked(request_id, user_id, state)
                raise _conflict_for_state(state)
            return req
        resolved = self._resolved_states.get(request_id)
        if resolved is not None:
            resolved_user_id, resolved_state, expires_at = resolved
            if resolved_user_id == user_id and expires_at > time.monotonic():
                raise _conflict_for_state(resolved_state)
        raise ApprovalNotFoundError("Pending approval request not found")

    def _get_pending_for_user(self, request_id: str, user_id: str) -> PendingApprovalRequest:
        with self._lock:
            return self._get_pending_for_user_locked(request_id, user_id)

    def _transition_pending_locked(
        self,
        req: PendingApprovalRequest,
        *,
        user_id: str,
        new_state: RequestState,
    ) -> None:
        if req.user_id != user_id:
            raise ApprovalNotFoundError("Pending approval request not found")
        if req.state != "pending":
            raise _conflict_for_state(req.state)
        if req.future.done():
            state: RequestState = "cancelled" if req.future.cancelled() else "timed_out"
            req.state = state
            self._pending.pop(req.id, None)
            self._record_resolved_locked(req.id, user_id, state)
            raise _conflict_for_state(state)
        if self._pending.get(req.id) is not req:
            raise _conflict_for_state("timed_out")
        # The request stays in _pending until _settle records its decision: the approve and deny
        # routes run in a worker thread, and a wait call in between must still find it (#3490).
        req.state = new_state

    def _settle(
        self,
        req: PendingApprovalRequest,
        *,
        user_id: str,
        state: RequestState,
        decision: ApprovalDecision,
    ) -> None:
        """Record a transitioned request's decision, drop it from _pending, wake its waiters."""
        with self._lock:
            if self._pending.get(req.id) is req:
                self._pending.pop(req.id)
            self._record_resolved_locked(req.id, user_id, state, req=req, decision=decision)
        _resolve_future(req.future, decision)

    def _resolve_scope_value(self, req: PendingApprovalRequest, scope: ScopeType) -> str | None:
        if scope == "session":
            if not req.session_id:
                raise ApprovalInvalidInputError(
                    "Session scope is unavailable because this request has no session"
                )
            return req.session_id
        if scope == "host":
            if not req.host_id:
                raise ApprovalInvalidInputError(
                    "Host scope is unavailable because this request has no host"
                )
            return req.host_id
        if scope == "everywhere":
            return None
        raise ApprovalInvalidInputError(f"Unsupported scope: {scope!r}")

    def begin_approve_challenge(
        self,
        *,
        request_id: str,
        user_id: str,
        duration: DurationKind = "once",
        scope: ScopeType = "session",
        target_pattern: str | None = None,
        origin: str,
        rp_id: str,
    ) -> dict[str, Any]:
        """Issue a WebAuthn challenge cryptographically bound to the card and grant choices."""
        req = self._get_pending_for_user(request_id, user_id)
        resolved_pattern = target_pattern if target_pattern is not None else req.target
        scope_value = self._resolve_scope_value(req, scope)
        try:
            validate_grant_parameters(
                action_kind=req.action_kind,
                target=req.target,
                target_pattern=resolved_pattern,
                duration=duration,
                scope_type=scope,
                scope_value=scope_value,
                has_writable_path_warning=req.has_writable_path_warning(),
                session_attribution_verified=req.session_attribution_verified,
                exact_only=bool((req.exec_constraints or {}).get(EGRESS_EXACT_ONLY_KEY)),
            )
        except ValueError as exc:
            raise ApprovalInvalidInputError(str(exc)) from exc

        passkeys = self.store.list_passkeys(user_id)
        if not passkeys:
            raise ApprovalForbiddenError(
                f"No passkey enrolled. Enroll a passkey at {ENROLMENT_PAGE_PATH}."
            )

        now_mono = time.monotonic()
        nonce = secrets.token_bytes(32)
        expected_challenge = derive_approval_challenge(
            nonce=nonce,
            request_id=req.id,
            user_id=user_id,
            action_kind=req.action_kind,
            target_pattern=resolved_pattern,
            duration=duration,
            scope_type=scope,
            scope_value=scope_value,
            exec_constraints=req.exec_constraints,
        )
        challenge_id = f"ach_{secrets.token_urlsafe(24)}"
        with self._lock:
            self._prune_challenges_locked(now_mono)
            self._challenges[challenge_id] = _PendingApprovalChallenge(
                challenge_id=challenge_id,
                request_id=req.id,
                user_id=user_id,
                action_kind=req.action_kind,
                target_pattern=resolved_pattern,
                duration=duration,
                scope_type=scope,
                scope_value=scope_value,
                nonce=nonce,
                expected_challenge=expected_challenge,
                origin=origin,
                rp_id=rp_id,
                expires_at=now_mono + _CHALLENGE_TTL_SECONDS,
                exec_constraints=req.exec_constraints,
            )
        options = self.webauthn.build_authentication_options(
            rp_id=rp_id,
            challenge=expected_challenge,
            passkeys=passkeys,
        )
        return {
            "challenge_id": challenge_id,
            "options": options,
            "binding": {
                "request_id": req.id,
                "action_kind": req.action_kind,
                "target_pattern": resolved_pattern,
                "duration": duration,
                "scope": scope,
                "scope_value": scope_value,
            },
        }

    def step_up_methods(self, user_id: str) -> list[StepUpMethod]:
        """Fresh re-authentication methods *user_id* can use, fastest first.

        A passkey when one is enrolled, then the deployment's own sign-in: a
        fresh OIDC login when the provider can force one, the account password
        when the account has one. An empty list means approvals fail closed.
        """
        methods: list[StepUpMethod] = []
        if self._passkeys_allowed and self.store.count_passkeys(user_id) > 0:
            methods.append("passkey")
        if self._oidc_step_up:
            methods.append("oidc")
        if self._password_hash_for(user_id) is not None:
            methods.append("password")
        return methods

    def configure_step_up(
        self,
        *,
        oidc: bool = False,
        password_hash_lookup: Callable[[str], str | None] | None = None,
        passkeys: bool = True,
    ) -> None:
        """Enable the auth-layer step-up methods this deployment offers besides passkeys.

        :param oidc: The auth provider can force a fresh OIDC re-authentication
            (see :func:`omnigent.server.step_up.oidc_step_up_available`).
        :param password_hash_lookup: Returns a user's account password hash, or
            ``None`` when the account has no password (``accounts`` auth).
        :param passkeys: ``False`` turns passkey approval and enrolment off
            (see :func:`omnigent.server.step_up.passkeys_allowed`).
        """
        self._oidc_step_up = oidc
        self._password_hash_lookup = password_hash_lookup
        self._passkeys_allowed = passkeys

    @property
    def passkeys_allowed(self) -> bool:
        """Whether this server offers passkey approval and passkey enrolment."""
        return self._passkeys_allowed

    def require_passkeys_allowed(self) -> None:
        """Refuse a passkey challenge, assertion or enrolment when passkeys are off.

        :raises ApprovalForbiddenError: When the server confirms approvals by SSO only.
        """
        if not self._passkeys_allowed:
            raise ApprovalForbiddenError(PASSKEYS_OFF_MESSAGE)

    def _password_hash_for(self, user_id: str) -> str | None:
        if self._password_hash_lookup is None:
            return None
        return self._password_hash_lookup(user_id)

    def _validated_choice(
        self,
        req: PendingApprovalRequest,
        *,
        duration: DurationKind,
        scope: ScopeType,
        target_pattern: str | None,
    ) -> tuple[str, str | None]:
        resolved_pattern = target_pattern if target_pattern is not None else req.target
        scope_value = self._resolve_scope_value(req, scope)
        try:
            validate_grant_parameters(
                action_kind=req.action_kind,
                target=req.target,
                target_pattern=resolved_pattern,
                duration=duration,
                scope_type=scope,
                scope_value=scope_value,
                has_writable_path_warning=req.has_writable_path_warning(),
                session_attribution_verified=req.session_attribution_verified,
                exact_only=bool((req.exec_constraints or {}).get(EGRESS_EXACT_ONLY_KEY)),
            )
        except ValueError as exc:
            raise ApprovalInvalidInputError(str(exc)) from exc
        return resolved_pattern, scope_value

    def begin_oidc_step_up(
        self,
        *,
        request_id: str,
        user_id: str,
        duration: DurationKind = "once",
        scope: ScopeType = "session",
        target_pattern: str | None = None,
        browser_secret: str,
    ) -> StepUpTicket:
        """Issue an OIDC step-up ticket bound to this card, the grant options and the browser."""
        if not self._oidc_step_up:
            raise ApprovalForbiddenError("OIDC re-authentication is not available on this server")
        req = self._get_pending_for_user(request_id, user_id)
        resolved_pattern, scope_value = self._validated_choice(
            req, duration=duration, scope=scope, target_pattern=target_pattern
        )
        binding = approval_binding(
            request_id=req.id,
            user_id=user_id,
            action_kind=req.action_kind,
            target_pattern=resolved_pattern,
            duration=duration,
            scope_type=scope,
            scope_value=scope_value,
            exec_constraints=req.exec_constraints,
        )
        try:
            return self.step_up.begin(
                user_id=user_id,
                purpose="approval",
                binding=binding,
                browser_secret=browser_secret,
            )
        except StepUpError as exc:
            raise ApprovalForbiddenError(str(exc)) from exc

    def complete_approve(
        self,
        *,
        request_id: str,
        user_id: str,
        challenge_id: str | None = None,
        duration: DurationKind = "once",
        scope: ScopeType = "session",
        target_pattern: str | None = None,
        credential: dict[str, Any] | None = None,
        password: str | None = None,
        step_up_id: str | None = None,
        browser_secret: str | None = None,
    ) -> ApprovalGrant:
        """Verify a fresh card-bound re-authentication, issue a signed grant, wake the waiter.

        Exactly one proof is accepted: a card-bound passkey assertion
        (``challenge_id`` + ``credential``), the account password, or a
        verified OIDC step-up ticket (``step_up_id``) bound to this card and
        these grant options. The session cookie alone never approves.
        """
        has_passkey_proof = (
            bool(challenge_id) and isinstance(credential, dict) and bool(credential)
        )
        if not (has_passkey_proof or password or step_up_id):
            raise ApprovalForbiddenError(
                "Fresh re-authentication (passkey, password, or sign-in) is required "
                "to approve this request"
            )

        req = self._get_pending_for_user(request_id, user_id)
        resolved_pattern, scope_value = self._validated_choice(
            req, duration=duration, scope=scope, target_pattern=target_pattern
        )

        if has_passkey_proof:
            assert challenge_id is not None and credential is not None
            self.require_passkeys_allowed()
            proof_id = self._verify_passkey_proof(
                req,
                user_id=user_id,
                challenge_id=challenge_id,
                credential=credential,
                resolved_pattern=resolved_pattern,
                duration=duration,
                scope=scope,
                scope_value=scope_value,
            )
            step_up_method: StepUpMethod = "passkey"
        elif password:
            password_hash = self._password_hash_for(user_id)
            if password_hash is None:
                raise ApprovalForbiddenError(
                    "This account has no password to re-authenticate with"
                )
            try:
                verify_password(password, password_hash)
            except InvalidPasswordError as exc:
                raise ApprovalForbiddenError("Incorrect account password") from exc
            proof_id = STEP_UP_PASSWORD_PROOF_ID
            step_up_method = "password"
        else:
            assert step_up_id is not None
            try:
                self.step_up.consume(
                    step_up_id,
                    user_id=user_id,
                    purpose="approval",
                    binding=approval_binding(
                        request_id=req.id,
                        user_id=user_id,
                        action_kind=req.action_kind,
                        target_pattern=resolved_pattern,
                        duration=duration,
                        scope_type=scope,
                        scope_value=scope_value,
                        exec_constraints=req.exec_constraints,
                    ),
                    browser_secret=browser_secret,
                )
            except StepUpError as exc:
                raise ApprovalForbiddenError(str(exc)) from exc
            proof_id = STEP_UP_OIDC_PROOF_ID
            step_up_method = "oidc"

        now = self.now()
        return self._mint_approved_grant(
            req,
            user_id=user_id,
            resolved_pattern=resolved_pattern,
            duration=duration,
            scope=scope,
            scope_value=scope_value,
            proof_id=proof_id,
            step_up_method=step_up_method,
            now=now,
        )

    def _verify_passkey_proof(
        self,
        req: PendingApprovalRequest,
        *,
        user_id: str,
        challenge_id: str,
        credential: dict[str, Any],
        resolved_pattern: str,
        duration: DurationKind,
        scope: ScopeType,
        scope_value: str | None,
    ) -> str:
        """Verify a card-bound passkey assertion; return the passkey id."""
        with self._lock:
            challenge_rec = self._challenges.pop(challenge_id, None)
        if challenge_rec is None or challenge_rec.expires_at <= time.monotonic():
            raise ApprovalForbiddenError("Approval challenge is missing or expired")
        if challenge_rec.user_id != user_id or challenge_rec.request_id != req.id:
            raise ApprovalForbiddenError(
                "Passkey assertion was issued for a different request or user"
            )

        recomputed_challenge = derive_approval_challenge(
            nonce=challenge_rec.nonce,
            request_id=req.id,
            user_id=user_id,
            action_kind=req.action_kind,
            target_pattern=resolved_pattern,
            duration=duration,
            scope_type=scope,
            scope_value=scope_value,
            exec_constraints=req.exec_constraints,
        )
        if recomputed_challenge != challenge_rec.expected_challenge:
            raise ApprovalForbiddenError(
                "Passkey assertion does not match the submitted duration, scope, or target"
            )

        cred_id = credential.get("id") or credential.get("rawId")
        if not isinstance(cred_id, str) or not cred_id:
            raise ApprovalForbiddenError("Passkey assertion is missing credential id")
        passkey = self.store.get_passkey_by_credential_id(user_id, cred_id)
        if passkey is None:
            raise ApprovalForbiddenError("Passkey is not enrolled for this user")

        try:
            verified = self.webauthn.verify_authentication(
                credential=credential,
                expected_challenge=recomputed_challenge,
                expected_rp_id=challenge_rec.rp_id,
                expected_origin=challenge_rec.origin,
                passkey=passkey,
            )
        except WebAuthnError as exc:
            raise ApprovalForbiddenError(str(exc)) from exc

        self.store.record_passkey_use(
            passkey.id, user_id, new_sign_count=verified.new_sign_count, now=self.now()
        )
        return passkey.id

    def _mint_approved_grant(
        self,
        req: PendingApprovalRequest,
        *,
        user_id: str,
        resolved_pattern: str,
        duration: DurationKind,
        scope: ScopeType,
        scope_value: str | None,
        proof_id: str,
        step_up_method: StepUpMethod,
        now: int,
    ) -> ApprovalGrant:
        # Transition pending -> approved atomically before minting/persisting any grant.
        with self._lock:
            self._transition_pending_locked(req, user_id=user_id, new_state="approved")

        stored_grant: ApprovalGrant | None = None
        try:
            grant_id = f"grant_{uuid.uuid4().hex}"
            expires_at = compute_grant_expiry(
                duration, created_at=now, action_kind=req.action_kind
            )
            signing_constraints: dict[str, Any] | None = None
            stored_constraints: dict[str, Any] | None = None
            if req.exec_constraints is not None:
                durable = {
                    k: req.exec_constraints[k]
                    for k in _SUDO_DURABLE_CONSTRAINT_KEYS
                    if k in req.exec_constraints
                }
                if duration == "once":
                    signing_constraints = dict(req.exec_constraints)
                    stored_constraints = dict(durable)
                    if req.exec_constraints.get("argv0_sha256"):
                        stored_constraints["argv0_sha256"] = req.exec_constraints["argv0_sha256"]
                else:
                    signing_constraints = dict(durable)
                    stored_constraints = dict(durable)
            signed_token = self.signer.sign_grant_claims(
                grant_id=grant_id,
                user_id=user_id,
                action_kind=req.action_kind,
                target_pattern=resolved_pattern,
                scope_type=scope,
                scope_value=scope_value,
                duration_kind=duration,
                created_at=now,
                expires_at=expires_at,
                exec_constraints=signing_constraints,
            )
            grant = ApprovalGrant(
                id=grant_id,
                user_id=user_id,
                action_kind=req.action_kind,
                target_pattern=resolved_pattern,
                scope_type=scope,
                scope_value=scope_value,
                duration_kind=duration,
                passkey_id=proof_id,
                request_id=req.id,
                signed_token=signed_token,
                created_at=now,
                expires_at=expires_at,
                exec_constraints=stored_constraints,
            )
            stored_grant = self.store.create_grant(grant)
            self.store.append_audit_event(
                user_id=user_id,
                event_type="approved",
                request_id=req.id,
                grant_id=stored_grant.id,
                action_kind=req.action_kind,
                target=req.target,
                session_id=req.session_id,
                host_id=req.host_id,
                harness=req.harness,
                detail={
                    "target_pattern": resolved_pattern,
                    "duration": duration,
                    "scope_type": scope,
                    "scope_value": scope_value,
                    "passkey_id": proof_id,
                    "step_up_method": step_up_method,
                },
                now=now,
            )
        except BaseException:
            # Fail closed with a final answer, so a waiter neither hangs on "pending" nor gets 404.
            # A grant already persisted (only its audit write failed) is revoked first, so the
            # refusal is not contradicted by a lasting grant that later requests would match.
            try:
                if stored_grant is not None:
                    self.store.revoke_grant(stored_grant.id, user_id, now=now)
            finally:
                self._settle(
                    req,
                    user_id=user_id,
                    state="denied",
                    decision=ApprovalDecision(
                        approved=False,
                        status="denied",
                        reason="Approval failed: it could not be recorded",
                    ),
                )
            raise

        self._settle(
            req,
            user_id=user_id,
            state="approved",
            decision=ApprovalDecision(approved=True, status="approved", grant=stored_grant),
        )
        return stored_grant

    def deny(
        self, *, request_id: str, user_id: str, reason: str | None = None
    ) -> PendingApprovalRequest:
        """Deny a pending request without requiring a passkey assertion."""
        with self._lock:
            req = self._get_pending_for_user_locked(request_id, user_id)
            self._transition_pending_locked(req, user_id=user_id, new_state="denied")
        now = self.now()
        message = (reason or "").strip() or "Denied by owner"
        decision = ApprovalDecision(approved=False, status="denied", reason=message)
        try:
            self.store.append_audit_event(
                user_id=user_id,
                event_type="denied",
                request_id=req.id,
                action_kind=req.action_kind,
                target=req.target,
                session_id=req.session_id,
                host_id=req.host_id,
                harness=req.harness,
                detail={"reason": message[:512]},
                now=now,
            )
        finally:
            # The owner denied: that stands even when the audit write fails.
            if req.action_kind == EGRESS_ACTION_KIND:
                with self._lock:
                    self._remember_egress_denial_locked(req)
            self._settle(req, user_id=user_id, state="denied", decision=decision)
        return req

    def _remember_egress_denial_locked(self, req: PendingApprovalRequest) -> None:
        now_mono = time.monotonic()
        if len(self._egress_denied) > _MAX_RESOLVED_STATES:
            self._egress_denied = {k: v for k, v in self._egress_denied.items() if v > now_mono}
        self._egress_denied[(req.user_id, req.session_id, req.target)] = (
            now_mono + EGRESS_DENY_MEMORY_SECONDS
        )

    # ── Grants & audit management ─────────────────────────────────

    def list_live_grants(self, user_id: str) -> list[ApprovalGrant]:
        return [
            g
            for g in self.store.list_live_grants(user_id, now=self.now())
            if g.duration_kind != "once"
        ]

    def revoke_grant(self, grant_id: str, user_id: str) -> ApprovalGrant:
        now = self.now()
        revoked = self.store.revoke_grant(grant_id, user_id, now=now)
        if revoked is None:
            raise ApprovalNotFoundError("Grant not found")
        self.store.append_audit_event(
            user_id=user_id,
            event_type="grant_revoked",
            grant_id=revoked.id,
            action_kind=revoked.action_kind,
            target=revoked.target_pattern,
            session_id=revoked.scope_value if revoked.scope_type == "session" else None,
            host_id=revoked.scope_value if revoked.scope_type == "host" else None,
            detail={"scope_type": revoked.scope_type, "scope_value": revoked.scope_value},
            now=now,
        )
        return revoked

    def revoke_all_grants(self, user_id: str) -> int:
        now = self.now()
        revoked = self.store.revoke_all_grants(user_id, now=now)
        for grant in revoked:
            self.store.append_audit_event(
                user_id=user_id,
                event_type="grant_revoked",
                grant_id=grant.id,
                action_kind=grant.action_kind,
                target=grant.target_pattern,
                session_id=grant.scope_value if grant.scope_type == "session" else None,
                host_id=grant.scope_value if grant.scope_type == "host" else None,
                detail={"scope_type": grant.scope_type, "scope_value": grant.scope_value},
                now=now,
            )
        return len(revoked)

    def list_audit_events(self, user_id: str, *, limit: int = 100) -> list[ApprovalAuditEvent]:
        return self.store.list_audit_events(user_id, limit=limit)
