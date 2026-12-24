"""SQLAlchemy-backed store for passkeys, enrolment codes, approval grants, and audit logs."""

from __future__ import annotations

import hashlib
import json
import secrets
import uuid
from typing import Any, cast

from sqlalchemy import CursorResult, and_, func, literal, or_, select, update
from sqlalchemy.exc import IntegrityError

from omnigent.db.db_models import (
    SqlApprovalAuditEvent,
    SqlApprovalGrant,
    SqlPasskeyEnrolmentCode,
    SqlUserPasskey,
    current_workspace_id,
)
from omnigent.db.utils import (
    get_or_create_engine,
    make_named_managed_session_maker,
    now_epoch,
)
from omnigent.stores.approval_store import (
    ApprovalAuditEvent,
    ApprovalGrant,
    DuplicatePasskeyError,
    DurationKind,
    ScopeType,
    UserPasskey,
)


def _hash_enrolment_code(code: str) -> str:
    return hashlib.sha256(code.strip().encode("utf-8")).hexdigest()


def _passkey_from_row(row: SqlUserPasskey) -> UserPasskey:
    transports: list[str] = []
    if row.transports:
        try:
            parsed = json.loads(row.transports)
            if isinstance(parsed, list):
                transports = [str(item) for item in parsed]
        except json.JSONDecodeError:
            transports = []
    return UserPasskey(
        id=row.id,
        user_id=row.user_id,
        credential_id_b64=row.credential_id_b64,
        public_key=bytes(row.public_key),
        sign_count=int(row.sign_count),
        name=row.name,
        transports=transports,
        aaguid=row.aaguid,
        created_at=int(row.created_at),
        last_used_at=int(row.last_used_at) if row.last_used_at is not None else None,
    )


def _grant_from_row(row: SqlApprovalGrant) -> ApprovalGrant:
    exec_constraints: dict[str, Any] | None = None
    if row.exec_constraints_json:
        try:
            parsed = json.loads(row.exec_constraints_json)
            if isinstance(parsed, dict):
                exec_constraints = parsed
        except json.JSONDecodeError:
            exec_constraints = None
    return ApprovalGrant(
        id=row.id,
        user_id=row.user_id,
        action_kind=row.action_kind,
        target_pattern=row.target_pattern,
        scope_type=cast("ScopeType", row.scope_type),
        scope_value=row.scope_value,
        duration_kind=cast("DurationKind", row.duration_kind),
        passkey_id=row.passkey_id,
        request_id=row.request_id,
        signed_token=row.signed_token,
        created_at=int(row.created_at),
        expires_at=int(row.expires_at) if row.expires_at is not None else None,
        consumed_at=int(row.consumed_at) if row.consumed_at is not None else None,
        revoked_at=int(row.revoked_at) if row.revoked_at is not None else None,
        last_used_at=int(row.last_used_at) if row.last_used_at is not None else None,
        use_count=int(row.use_count),
        exec_constraints=exec_constraints,
    )


def _audit_from_row(row: SqlApprovalAuditEvent) -> ApprovalAuditEvent:
    detail: dict[str, object] | None = None
    if row.detail_json:
        try:
            parsed = json.loads(row.detail_json)
            if isinstance(parsed, dict):
                detail = parsed
        except json.JSONDecodeError:
            detail = None
    return ApprovalAuditEvent(
        id=row.id,
        user_id=row.user_id,
        event_type=row.event_type,
        request_id=row.request_id,
        grant_id=row.grant_id,
        action_kind=row.action_kind,
        target=row.target,
        session_id=row.session_id,
        host_id=row.host_id,
        harness=row.harness,
        detail=detail,
        created_at=int(row.created_at),
    )


class SqlAlchemyApprovalStore:
    """SQLAlchemy persistence for passkeys, approval grants, and approval audit logs."""

    def __init__(self, db_uri: str) -> None:
        self._db_uri = db_uri
        self.storage_location = db_uri
        self._engine = get_or_create_engine(db_uri)
        self._managed_session = make_named_managed_session_maker(
            self._engine, query_name_prefix="approval_store"
        )

    # ── Passkeys ──────────────────────────────────────────────────

    def count_passkeys(self, user_id: str) -> int:
        ws = current_workspace_id()
        with self._managed_session("passkeys.count_for_user") as session:
            count = session.scalar(
                select(func.count())
                .select_from(SqlUserPasskey)
                .where(
                    SqlUserPasskey.workspace_id == ws,
                    SqlUserPasskey.user_id == user_id,
                )
            )
            return int(count or 0)

    def list_passkeys(self, user_id: str) -> list[UserPasskey]:
        ws = current_workspace_id()
        with self._managed_session("passkeys.list_for_user") as session:
            rows = session.scalars(
                select(SqlUserPasskey)
                .where(
                    SqlUserPasskey.workspace_id == ws,
                    SqlUserPasskey.user_id == user_id,
                )
                .order_by(SqlUserPasskey.created_at.asc(), SqlUserPasskey.id.asc())
            ).all()
            return [_passkey_from_row(row) for row in rows]

    def get_passkey_by_credential_id(
        self, user_id: str, credential_id_b64: str
    ) -> UserPasskey | None:
        ws = current_workspace_id()
        with self._managed_session("passkeys.get_by_credential_id") as session:
            row = session.scalar(
                select(SqlUserPasskey).where(
                    SqlUserPasskey.workspace_id == ws,
                    SqlUserPasskey.user_id == user_id,
                    SqlUserPasskey.credential_id_b64 == credential_id_b64,
                )
            )
            return _passkey_from_row(row) if row is not None else None

    def find_passkey_by_credential_id(self, credential_id_b64: str) -> UserPasskey | None:
        """Find whose passkey *credential_id_b64* is; credential ids are unique across users."""
        ws = current_workspace_id()
        with self._managed_session("passkeys.find_by_credential_id") as session:
            row = session.scalar(
                select(SqlUserPasskey).where(
                    SqlUserPasskey.workspace_id == ws,
                    SqlUserPasskey.credential_id_b64 == credential_id_b64,
                )
            )
            return _passkey_from_row(row) if row is not None else None

    def create_passkey(
        self,
        *,
        user_id: str,
        credential_id_b64: str,
        public_key: bytes,
        sign_count: int,
        name: str,
        transports: list[str] | None = None,
        aaguid: str | None = None,
        now: int | None = None,
    ) -> UserPasskey:
        ws = current_workspace_id()
        ts = now if now is not None else now_epoch()
        passkey_id = f"pk_{uuid.uuid4().hex}"
        row = SqlUserPasskey(
            workspace_id=ws,
            id=passkey_id,
            user_id=user_id,
            credential_id_b64=credential_id_b64,
            public_key=public_key,
            sign_count=sign_count,
            name=name[:128],
            transports=json.dumps(transports or [])[:256],
            aaguid=aaguid[:64] if aaguid else None,
            created_at=ts,
            last_used_at=None,
        )
        try:
            with self._managed_session("passkeys.create") as session:
                session.add(row)
        except IntegrityError as exc:
            raise DuplicatePasskeyError("Passkey credential is already enrolled") from exc
        return _passkey_from_row(row)

    def record_passkey_use(
        self, passkey_id: str, user_id: str, *, new_sign_count: int, now: int | None = None
    ) -> bool:
        """Store a verified assertion's signature counter, which may only move forward.

        :returns: ``False``, storing nothing, when the passkey is gone or another assertion
            already took the counter this far (a replay, or a cloned authenticator).
            Authenticators without a counter always send 0, which is accepted.
        """
        ws = current_workspace_id()
        ts = now if now is not None else now_epoch()
        with self._managed_session("passkeys.record_use") as session:
            result = session.execute(
                update(SqlUserPasskey)
                .where(
                    SqlUserPasskey.workspace_id == ws,
                    SqlUserPasskey.id == passkey_id,
                    SqlUserPasskey.user_id == user_id,
                    or_(
                        SqlUserPasskey.sign_count < new_sign_count,
                        and_(SqlUserPasskey.sign_count == 0, literal(new_sign_count) == 0),
                    ),
                )
                .values(sign_count=new_sign_count, last_used_at=ts)
            )
            return bool(cast("CursorResult[Any]", result).rowcount)

    def delete_passkey(self, passkey_id: str, user_id: str) -> bool:
        ws = current_workspace_id()
        with self._managed_session("passkeys.delete") as session:
            row = session.scalar(
                select(SqlUserPasskey).where(
                    SqlUserPasskey.workspace_id == ws,
                    SqlUserPasskey.id == passkey_id,
                    SqlUserPasskey.user_id == user_id,
                )
            )
            if row is None:
                return False
            session.delete(row)
            return True

    # ── Enrolment codes (non-password first enrolment) ────────────

    def create_enrolment_code(
        self,
        user_id: str,
        *,
        ttl_seconds: int = 600,
        now: int | None = None,
    ) -> tuple[str, int]:
        """Mint a single-use server enrolment code; returns ``(plaintext_code, expires_at)``."""
        ws = current_workspace_id()
        ts = now if now is not None else now_epoch()
        expires_at = ts + max(30, ttl_seconds)
        plaintext = secrets.token_urlsafe(24)
        code_hash = _hash_enrolment_code(plaintext)
        row = SqlPasskeyEnrolmentCode(
            workspace_id=ws,
            code_hash=code_hash,
            user_id=user_id,
            created_at=ts,
            expires_at=expires_at,
            redeemed_at=None,
        )
        with self._managed_session("passkeys.create_enrolment_code") as session:
            session.add(row)
        return plaintext, expires_at

    def redeem_enrolment_code(
        self, user_id: str, plaintext_code: str, *, now: int | None = None
    ) -> bool:
        """Atomically redeem a valid, unexpired one-time enrolment code for *user_id*."""
        if not plaintext_code or not plaintext_code.strip():
            return False
        ws = current_workspace_id()
        ts = now if now is not None else now_epoch()
        code_hash = _hash_enrolment_code(plaintext_code)
        with self._managed_session("passkeys.redeem_enrolment_code") as session:
            result = session.execute(
                update(SqlPasskeyEnrolmentCode)
                .where(
                    SqlPasskeyEnrolmentCode.workspace_id == ws,
                    SqlPasskeyEnrolmentCode.code_hash == code_hash,
                    SqlPasskeyEnrolmentCode.user_id == user_id,
                    SqlPasskeyEnrolmentCode.redeemed_at.is_(None),
                    SqlPasskeyEnrolmentCode.expires_at >= ts,
                )
                .values(redeemed_at=ts)
            )
            return bool(cast("CursorResult[Any]", result).rowcount)

    # ── Grants ────────────────────────────────────────────────────

    def create_grant(self, grant: ApprovalGrant) -> ApprovalGrant:
        ws = current_workspace_id()
        exec_constraints_json: str | None = None
        if grant.exec_constraints is not None:
            exec_constraints_json = json.dumps(
                grant.exec_constraints, sort_keys=True, separators=(",", ":")
            )
        row = SqlApprovalGrant(
            workspace_id=ws,
            id=grant.id,
            user_id=grant.user_id,
            action_kind=grant.action_kind,
            target_pattern=grant.target_pattern,
            scope_type=grant.scope_type,
            scope_value=grant.scope_value,
            duration_kind=grant.duration_kind,
            passkey_id=grant.passkey_id,
            request_id=grant.request_id,
            signed_token=grant.signed_token,
            exec_constraints_json=exec_constraints_json,
            created_at=grant.created_at,
            expires_at=grant.expires_at,
            consumed_at=grant.consumed_at,
            revoked_at=grant.revoked_at,
            last_used_at=grant.last_used_at,
            use_count=grant.use_count,
        )
        with self._managed_session("approval_grants.create") as session:
            session.add(row)
        return _grant_from_row(row)

    def get_grant(self, grant_id: str, user_id: str) -> ApprovalGrant | None:
        ws = current_workspace_id()
        with self._managed_session("approval_grants.get") as session:
            row = session.scalar(
                select(SqlApprovalGrant).where(
                    SqlApprovalGrant.workspace_id == ws,
                    SqlApprovalGrant.id == grant_id,
                    SqlApprovalGrant.user_id == user_id,
                )
            )
            return _grant_from_row(row) if row is not None else None

    def list_live_grants(
        self,
        user_id: str,
        *,
        action_kind: str | None = None,
        now: int | None = None,
    ) -> list[ApprovalGrant]:
        """List unrevoked, unconsumed, unexpired grants for *user_id*, newest first."""
        ws = current_workspace_id()
        ts = now if now is not None else now_epoch()
        stmt = select(SqlApprovalGrant).where(
            SqlApprovalGrant.workspace_id == ws,
            SqlApprovalGrant.user_id == user_id,
            SqlApprovalGrant.revoked_at.is_(None),
            SqlApprovalGrant.consumed_at.is_(None),
            (SqlApprovalGrant.expires_at.is_(None) | (SqlApprovalGrant.expires_at > ts)),
        )
        if action_kind is not None:
            stmt = stmt.where(SqlApprovalGrant.action_kind == action_kind)
        stmt = stmt.order_by(SqlApprovalGrant.created_at.desc(), SqlApprovalGrant.id.desc())
        with self._managed_session("approval_grants.list_live") as session:
            rows = session.scalars(stmt).all()
            return [_grant_from_row(row) for row in rows]

    def record_grant_use(
        self,
        grant_id: str,
        user_id: str,
        *,
        consume: bool = False,
        now: int | None = None,
    ) -> ApprovalGrant | None:
        ws = current_workspace_id()
        ts = now if now is not None else now_epoch()
        with self._managed_session("approval_grants.record_use") as session:
            row = session.scalar(
                select(SqlApprovalGrant).where(
                    SqlApprovalGrant.workspace_id == ws,
                    SqlApprovalGrant.id == grant_id,
                    SqlApprovalGrant.user_id == user_id,
                )
            )
            if row is None:
                return None
            row.last_used_at = ts
            row.use_count = int(row.use_count) + 1
            if consume and row.consumed_at is None:
                row.consumed_at = ts
            return _grant_from_row(row)

    def revoke_grant(
        self, grant_id: str, user_id: str, *, now: int | None = None
    ) -> ApprovalGrant | None:
        ws = current_workspace_id()
        ts = now if now is not None else now_epoch()
        with self._managed_session("approval_grants.revoke") as session:
            row = session.scalar(
                select(SqlApprovalGrant).where(
                    SqlApprovalGrant.workspace_id == ws,
                    SqlApprovalGrant.id == grant_id,
                    SqlApprovalGrant.user_id == user_id,
                )
            )
            if row is None:
                return None
            if row.revoked_at is None:
                row.revoked_at = ts
            return _grant_from_row(row)

    def revoke_all_grants(self, user_id: str, *, now: int | None = None) -> list[ApprovalGrant]:
        ws = current_workspace_id()
        ts = now if now is not None else now_epoch()
        with self._managed_session("approval_grants.revoke_all") as session:
            rows = session.scalars(
                select(SqlApprovalGrant).where(
                    SqlApprovalGrant.workspace_id == ws,
                    SqlApprovalGrant.user_id == user_id,
                    SqlApprovalGrant.revoked_at.is_(None),
                    SqlApprovalGrant.consumed_at.is_(None),
                )
            ).all()
            revoked: list[ApprovalGrant] = []
            for row in rows:
                row.revoked_at = ts
                revoked.append(_grant_from_row(row))
            return revoked

    # ── Audit log ─────────────────────────────────────────────────

    def append_audit_event(
        self,
        *,
        user_id: str,
        event_type: str,
        action_kind: str,
        target: str,
        request_id: str | None = None,
        grant_id: str | None = None,
        session_id: str | None = None,
        host_id: str | None = None,
        harness: str | None = None,
        detail: dict[str, Any] | None = None,
        now: int | None = None,
    ) -> ApprovalAuditEvent:
        ws = current_workspace_id()
        ts = now if now is not None else now_epoch()
        event_id = f"evt_{uuid.uuid4().hex}"
        detail_json: str | None = None
        if detail is not None:
            encoded = json.dumps(detail, sort_keys=True, separators=(",", ":"))
            detail_json = encoded[:2048]
        row = SqlApprovalAuditEvent(
            workspace_id=ws,
            id=event_id,
            user_id=user_id,
            event_type=event_type[:32],
            request_id=request_id[:64] if request_id else None,
            grant_id=grant_id[:64] if grant_id else None,
            action_kind=action_kind[:64],
            target=target[:512],
            session_id=session_id[:128] if session_id else None,
            host_id=host_id[:128] if host_id else None,
            harness=harness[:64] if harness else None,
            detail_json=detail_json,
            created_at=ts,
        )
        with self._managed_session("approval_audit.append") as session:
            session.add(row)
        return _audit_from_row(row)

    def list_audit_events(self, user_id: str, *, limit: int = 100) -> list[ApprovalAuditEvent]:
        ws = current_workspace_id()
        bounded = max(1, min(limit, 200))
        with self._managed_session("approval_audit.list_for_user") as session:
            rows = session.scalars(
                select(SqlApprovalAuditEvent)
                .where(
                    SqlApprovalAuditEvent.workspace_id == ws,
                    SqlApprovalAuditEvent.user_id == user_id,
                )
                .order_by(
                    SqlApprovalAuditEvent.created_at.desc(),
                    SqlApprovalAuditEvent.id.desc(),
                )
                .limit(bounded)
            ).all()
            return [_audit_from_row(row) for row in rows]
