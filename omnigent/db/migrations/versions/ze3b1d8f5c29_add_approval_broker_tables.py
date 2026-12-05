"""Add passkey and approval broker tables.

Revision ID: ze3b1d8f5c29
Revises: zd2a9c7e4b18
Create Date: 2026-11-30 00:00:00.000000

Adds ``user_passkeys``, ``passkey_enrolment_codes``, ``approval_grants``, and
``approval_audit_events`` for the passkey-enforced approval broker. All four
tables are inert while ``OMNIGENT_FEATURES`` does not include
``approval_broker``.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.mysql import VARBINARY

revision: str = "ze3b1d8f5c29"
down_revision: str | None = "zd2a9c7e4b18"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

_SQLITE_FAMILY = frozenset({"sqlite", "cloudflare_d1"})


def _binary(length: int) -> sa.types.TypeEngine[bytes]:
    return sa.LargeBinary().with_variant(VARBINARY(length), "mysql")


def _sqlite_checks(bind: sa.Connection, checks: dict[str, str]) -> list[sa.CheckConstraint]:
    if bind.dialect.name not in _SQLITE_FAMILY:
        return []
    return [sa.CheckConstraint(sql, name=name) for name, sql in checks.items()]


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if not inspector.has_table("user_passkeys"):
        op.create_table(
            "user_passkeys",
            sa.Column("workspace_id", sa.BigInteger(), nullable=False),
            sa.Column("id", sa.String(64), nullable=False),
            sa.Column("user_id", sa.String(128), nullable=False),
            sa.Column("credential_id_b64", sa.String(512), nullable=False),
            sa.Column("public_key", _binary(4096), nullable=False),
            sa.Column("sign_count", sa.BigInteger(), nullable=False),
            sa.Column("name", sa.String(128), nullable=False),
            sa.Column("transports", sa.String(256), nullable=True),
            sa.Column("aaguid", sa.String(64), nullable=True),
            sa.Column("created_at", sa.BigInteger(), nullable=False),
            sa.Column("last_used_at", sa.BigInteger(), nullable=True),
            sa.PrimaryKeyConstraint("workspace_id", "id"),
            *_sqlite_checks(
                bind,
                {
                    "ck_user_passkeys_workspace_id_integer": "typeof(workspace_id) = 'integer'",
                    "ck_user_passkeys_id_bytes": "length(CAST(id AS BLOB)) <= 256",
                    "ck_user_passkeys_user_id_bytes": "length(CAST(user_id AS BLOB)) <= 512",
                    "ck_user_passkeys_credential_id_bytes": (
                        "length(CAST(credential_id_b64 AS BLOB)) <= 2048"
                    ),
                    "ck_user_passkeys_public_key_bytes": (
                        "length(CAST(public_key AS BLOB)) <= 4096"
                    ),
                    "ck_user_passkeys_sign_count_integer": "typeof(sign_count) = 'integer'",
                    "ck_user_passkeys_created_at_integer": "typeof(created_at) = 'integer'",
                    "ck_user_passkeys_last_used_at_integer": (
                        "last_used_at IS NULL OR typeof(last_used_at) = 'integer'"
                    ),
                },
            ),
        )
        op.create_index(
            "ix_user_passkeys_user_created",
            "user_passkeys",
            ["workspace_id", "user_id", "created_at", "id"],
        )
        op.create_index(
            "uq_user_passkeys_credential_id",
            "user_passkeys",
            ["workspace_id", "credential_id_b64"],
            unique=True,
        )

    if not inspector.has_table("passkey_enrolment_codes"):
        op.create_table(
            "passkey_enrolment_codes",
            sa.Column("workspace_id", sa.BigInteger(), nullable=False),
            sa.Column("code_hash", sa.String(128), nullable=False),
            sa.Column("user_id", sa.String(128), nullable=False),
            sa.Column("created_at", sa.BigInteger(), nullable=False),
            sa.Column("expires_at", sa.BigInteger(), nullable=False),
            sa.Column("redeemed_at", sa.BigInteger(), nullable=True),
            sa.PrimaryKeyConstraint("workspace_id", "code_hash"),
            *_sqlite_checks(
                bind,
                {
                    "ck_passkey_enrolment_codes_workspace_id_integer": (
                        "typeof(workspace_id) = 'integer'"
                    ),
                    "ck_passkey_enrolment_codes_created_at_integer": (
                        "typeof(created_at) = 'integer'"
                    ),
                    "ck_passkey_enrolment_codes_expires_at_integer": (
                        "typeof(expires_at) = 'integer'"
                    ),
                    "ck_passkey_enrolment_codes_redeemed_at_integer": (
                        "redeemed_at IS NULL OR typeof(redeemed_at) = 'integer'"
                    ),
                },
            ),
        )
        op.create_index(
            "ix_passkey_enrolment_codes_user",
            "passkey_enrolment_codes",
            ["workspace_id", "user_id", "created_at", "code_hash"],
        )

    if not inspector.has_table("approval_grants"):
        op.create_table(
            "approval_grants",
            sa.Column("workspace_id", sa.BigInteger(), nullable=False),
            sa.Column("id", sa.String(64), nullable=False),
            sa.Column("user_id", sa.String(128), nullable=False),
            sa.Column("action_kind", sa.String(64), nullable=False),
            sa.Column("target_pattern", sa.String(512), nullable=False),
            sa.Column("scope_type", sa.String(32), nullable=False),
            sa.Column("scope_value", sa.String(256), nullable=True),
            sa.Column("duration_kind", sa.String(32), nullable=False),
            sa.Column("passkey_id", sa.String(64), nullable=False),
            sa.Column("request_id", sa.String(64), nullable=False),
            sa.Column("signed_token", sa.String(2048), nullable=False),
            sa.Column("created_at", sa.BigInteger(), nullable=False),
            sa.Column("expires_at", sa.BigInteger(), nullable=True),
            sa.Column("consumed_at", sa.BigInteger(), nullable=True),
            sa.Column("revoked_at", sa.BigInteger(), nullable=True),
            sa.Column("last_used_at", sa.BigInteger(), nullable=True),
            sa.Column("use_count", sa.BigInteger(), nullable=False),
            sa.PrimaryKeyConstraint("workspace_id", "id"),
            sa.CheckConstraint(
                "scope_type IN ('session', 'host', 'everywhere')",
                name="ck_approval_grants_scope_type",
            ),
            sa.CheckConstraint(
                "duration_kind IN ('once', '1h', 'until_revoked')",
                name="ck_approval_grants_duration_kind",
            ),
            *_sqlite_checks(
                bind,
                {
                    "ck_approval_grants_workspace_id_integer": "typeof(workspace_id) = 'integer'",
                    "ck_approval_grants_created_at_integer": "typeof(created_at) = 'integer'",
                    "ck_approval_grants_expires_at_integer": (
                        "expires_at IS NULL OR typeof(expires_at) = 'integer'"
                    ),
                    "ck_approval_grants_consumed_at_integer": (
                        "consumed_at IS NULL OR typeof(consumed_at) = 'integer'"
                    ),
                    "ck_approval_grants_revoked_at_integer": (
                        "revoked_at IS NULL OR typeof(revoked_at) = 'integer'"
                    ),
                    "ck_approval_grants_last_used_at_integer": (
                        "last_used_at IS NULL OR typeof(last_used_at) = 'integer'"
                    ),
                    "ck_approval_grants_use_count_integer": "typeof(use_count) = 'integer'",
                },
            ),
        )
        op.create_index(
            "ix_approval_grants_user_created",
            "approval_grants",
            ["workspace_id", "user_id", "created_at", "id"],
        )
        op.create_index(
            "ix_approval_grants_user_action",
            "approval_grants",
            ["workspace_id", "user_id", "action_kind", "id"],
        )

    if not inspector.has_table("approval_audit_events"):
        op.create_table(
            "approval_audit_events",
            sa.Column("workspace_id", sa.BigInteger(), nullable=False),
            sa.Column("id", sa.String(64), nullable=False),
            sa.Column("user_id", sa.String(128), nullable=False),
            sa.Column("event_type", sa.String(32), nullable=False),
            sa.Column("request_id", sa.String(64), nullable=True),
            sa.Column("grant_id", sa.String(64), nullable=True),
            sa.Column("action_kind", sa.String(64), nullable=False),
            sa.Column("target", sa.String(512), nullable=False),
            sa.Column("session_id", sa.String(128), nullable=True),
            sa.Column("host_id", sa.String(128), nullable=True),
            sa.Column("harness", sa.String(64), nullable=True),
            sa.Column("detail_json", sa.String(2048), nullable=True),
            sa.Column("created_at", sa.BigInteger(), nullable=False),
            sa.PrimaryKeyConstraint("workspace_id", "id"),
            *_sqlite_checks(
                bind,
                {
                    "ck_approval_audit_events_workspace_id_integer": (
                        "typeof(workspace_id) = 'integer'"
                    ),
                    "ck_approval_audit_events_created_at_integer": (
                        "typeof(created_at) = 'integer'"
                    ),
                },
            ),
        )
        op.create_index(
            "ix_approval_audit_events_user_created",
            "approval_audit_events",
            ["workspace_id", "user_id", "created_at", "id"],
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    for table in (
        "approval_audit_events",
        "approval_grants",
        "passkey_enrolment_codes",
        "user_passkeys",
    ):
        if inspector.has_table(table):
            op.drop_table(table)
