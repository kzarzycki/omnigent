"""add session_role_aliases and session_supersessions tables

Revision ID: ab3860c1d2e3
Revises: c7cea21941c5
Create Date: 2026-12-27 00:00:00.000000

Adds ``session_role_aliases`` (owner-scoped named ``role:<slug>`` aliases mapped
to a current session) and ``session_supersessions`` (``old_session_id ->
new_session_id`` forwarding links written by atomic rebind).

Deployment: additive, new tables only; older application code ignores them.
Roll back by downgrading this revision.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from omnigent.db.db_models import Uuid16

revision: str = "ab3860c1d2e3"  # pragma: allowlist secret
down_revision: str | None = "c7cea21941c5"  # pragma: allowlist secret
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create ``session_role_aliases`` and ``session_supersessions``."""
    op.create_table(
        "session_role_aliases",
        sa.Column("workspace_id", sa.BigInteger(), nullable=False),
        sa.Column("owner_id", sa.String(length=128), nullable=False),
        sa.Column("alias", sa.String(length=128), nullable=False),
        sa.Column("session_id", Uuid16(), nullable=False),
        sa.Column("previous_session_id", Uuid16(), nullable=True),
        sa.Column("created_at", sa.Integer(), nullable=False),
        sa.Column("updated_at", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("workspace_id", "owner_id", "alias"),
    )
    op.create_index(
        "ix_session_role_aliases_session_id",
        "session_role_aliases",
        ["workspace_id", "session_id"],
        unique=False,
    )

    op.create_table(
        "session_supersessions",
        sa.Column("workspace_id", sa.BigInteger(), nullable=False),
        sa.Column("old_session_id", Uuid16(), nullable=False),
        sa.Column("new_session_id", Uuid16(), nullable=False),
        sa.Column("alias", sa.String(length=128), nullable=True),
        sa.Column("superseded_at", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("workspace_id", "old_session_id"),
    )
    op.create_index(
        "ix_session_supersessions_new_session_id",
        "session_supersessions",
        ["workspace_id", "new_session_id"],
        unique=False,
    )


def downgrade() -> None:
    """Drop ``session_supersessions`` and ``session_role_aliases``."""
    op.drop_index("ix_session_supersessions_new_session_id", table_name="session_supersessions")
    op.drop_table("session_supersessions")
    op.drop_index("ix_session_role_aliases_session_id", table_name="session_role_aliases")
    op.drop_table("session_role_aliases")
