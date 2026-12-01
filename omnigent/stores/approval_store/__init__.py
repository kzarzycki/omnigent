"""Persistence contracts for passkeys, approval grants, and approval audit events."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

DurationKind = Literal["once", "1h", "until_revoked"]
ScopeType = Literal["session", "host", "everywhere"]
AuditEventType = Literal[
    "request_created",
    "approved",
    "denied",
    "timed_out",
    "cancelled",
    "no_passkey",
    "grant_used",
    "grant_revoked",
]


@dataclass(frozen=True)
class UserPasskey:
    """One enrolled WebAuthn passkey belonging to a user."""

    id: str
    user_id: str
    credential_id_b64: str
    public_key: bytes
    sign_count: int
    name: str
    transports: list[str]
    aaguid: str | None
    created_at: int
    last_used_at: int | None = None


@dataclass(frozen=True)
class ApprovalGrant:
    """A passkey-approved, server-signed grant stored in the database."""

    id: str
    user_id: str
    action_kind: str
    target_pattern: str
    scope_type: ScopeType
    scope_value: str | None
    duration_kind: DurationKind
    passkey_id: str
    request_id: str
    signed_token: str
    created_at: int
    expires_at: int | None
    consumed_at: int | None = None
    revoked_at: int | None = None
    last_used_at: int | None = None
    use_count: int = 0
    exec_constraints: dict[str, Any] | None = None


@dataclass(frozen=True)
class ApprovalAuditEvent:
    """One immutable record in the approval broker audit log."""

    id: str
    user_id: str
    event_type: str
    request_id: str | None
    grant_id: str | None
    action_kind: str
    target: str
    session_id: str | None
    host_id: str | None
    harness: str | None
    detail: dict[str, object] | None
    created_at: int


class DuplicatePasskeyError(ValueError):
    """Raised when attempting to enrol a WebAuthn credential ID that already exists."""


from omnigent.stores.approval_store.sqlalchemy_store import (  # noqa: E402
    SqlAlchemyApprovalStore,
)

__all__ = [
    "ApprovalAuditEvent",
    "ApprovalGrant",
    "AuditEventType",
    "DuplicatePasskeyError",
    "DurationKind",
    "ScopeType",
    "SqlAlchemyApprovalStore",
    "UserPasskey",
]
