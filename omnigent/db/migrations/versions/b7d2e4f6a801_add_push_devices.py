"""Add the ``push_devices`` table for phone push notifications.

Revision ID: b7d2e4f6a801
Revises: ab3860c1d2e3
Create Date: 2026-12-29 00:00:00.000000

Schema only: one row per phone app installation that a signed-in user registered
to receive notices. Nothing reads or writes it until the push feature ships.

Deploy this revision before the feature, which can roll back to this release at
any time: the table stays and nothing reads it. The downgrade drops the table;
phones register again the next time their app starts.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.mysql import BINARY, VARBINARY
from sqlalchemy.dialects.mysql import VARCHAR as MySQLVarchar

revision: str = "b7d2e4f6a801"  # pragma: allowlist secret
down_revision: str | None = "ab3860c1d2e3"  # pragma: allowlist secret
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

_TABLE = "push_devices"
_SQLITE_FAMILY = frozenset({"sqlite", "cloudflare_d1"})
_INTEGERS = (
    "workspace_id",
    "platform",
    "notify_filter",
    "hold_for_background_work",
    "created_at",
    "updated_at",
)
# SQLite enforces neither declared lengths nor types, so bound every column there.
_SQLITE_CHECKS = (
    ("user_id", "length(CAST(user_id AS BLOB)) <= 512", "bytes"),
    ("token", "length(CAST(token AS BLOB)) <= 4608", "bytes"),
    ("token_sha256", "length(CAST(token_sha256 AS BLOB)) <= 32", "bytes"),
    ("installation_id", "length(CAST(installation_id AS BLOB)) = 16", "uuid"),
    *((name, f"typeof({name}) = 'integer'", "integer") for name in _INTEGERS),
)


def _digest(length: int) -> sa.types.TypeEngine[bytes]:
    return sa.LargeBinary(length).with_variant(BINARY(length), "mysql")


def upgrade() -> None:
    bind = op.get_bind()
    if sa.inspect(bind).has_table(_TABLE):
        return
    checks = (
        [
            sa.CheckConstraint(
                f"{column} IS NULL OR {condition}", name=f"ck_push_devices_{column}_{suffix}"
            )
            for column, condition, suffix in _SQLITE_CHECKS
        ]
        if bind.dialect.name in _SQLITE_FAMILY
        else []
    )
    op.create_table(
        _TABLE,
        sa.Column("workspace_id", sa.BigInteger(), nullable=False),
        sa.Column("installation_id", _digest(16), nullable=False),
        sa.Column(
            "user_id",
            sa.String(128).with_variant(
                MySQLVarchar(128, charset="utf8mb4", collation="utf8mb4_0900_bin"), "mysql"
            ),
            nullable=False,
        ),
        sa.Column("platform", sa.SmallInteger(), nullable=False),
        sa.Column(
            "token", sa.LargeBinary().with_variant(VARBINARY(4608), "mysql"), nullable=False
        ),
        sa.Column("token_sha256", _digest(32), nullable=False),
        sa.Column("notify_filter", sa.SmallInteger(), nullable=False),
        sa.Column("hold_for_background_work", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
        sa.Column("updated_at", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint("workspace_id", "installation_id"),
        # Platform codes: 1 = android, 2 = ios.
        sa.CheckConstraint("platform IN (1, 2)", name="ck_push_devices_platform"),
        # Filter codes: 1 = all, 2 = questions, 3 = off.
        sa.CheckConstraint("notify_filter IN (1, 2, 3)", name="ck_push_devices_notify_filter"),
        *checks,
    )
    op.create_index("ix_push_devices_user", _TABLE, ["workspace_id", "user_id", "installation_id"])
    op.create_index(
        "uq_push_devices_token_sha256", _TABLE, ["workspace_id", "token_sha256"], unique=True
    )


def downgrade() -> None:
    op.drop_table(_TABLE)
