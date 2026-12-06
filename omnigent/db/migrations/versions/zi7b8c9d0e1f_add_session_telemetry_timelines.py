"""add session telemetry timeline tables

Revision ID: zi7b8c9d0e1f
Revises: zh6a7b8c9d0e
Create Date: 2026-12-06 00:00:00.000000

Adds ``session_usage_snapshots`` (per-turn token, cost, and context snapshots)
and ``session_wait_transitions`` (structured wait/idle reason intervals).
Both tables follow DBSPEC R032: no database-enforced foreign keys and
workspace-scoped composite primary keys.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from omnigent.db.db_models import Uuid16

revision: str = "zi7b8c9d0e1f"
down_revision: str | Sequence[str] | None = "zh6a7b8c9d0e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create ``session_usage_snapshots`` and ``session_wait_transitions``."""
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if not inspector.has_table("session_usage_snapshots"):
        op.create_table(
            "session_usage_snapshots",
            sa.Column("workspace_id", sa.BigInteger(), nullable=False),
            sa.Column("conversation_id", Uuid16(), nullable=False),
            sa.Column("id", Uuid16(), nullable=False),
            sa.Column("recorded_at_ms", sa.BigInteger(), nullable=False),
            sa.Column("turn_index", sa.Integer(), nullable=False),
            sa.Column("response_id", sa.String(128), nullable=True),
            sa.Column("model", sa.String(256), nullable=True),
            sa.Column("input_tokens", sa.BigInteger(), nullable=False),
            sa.Column("output_tokens", sa.BigInteger(), nullable=False),
            sa.Column("cache_read_input_tokens", sa.BigInteger(), nullable=False),
            sa.Column("cache_creation_input_tokens", sa.BigInteger(), nullable=False),
            sa.Column("reasoning_output_tokens", sa.BigInteger(), nullable=False),
            sa.Column("cost_usd", sa.Float(), nullable=True),
            sa.Column("context_tokens", sa.BigInteger(), nullable=True),
            sa.Column("context_window", sa.BigInteger(), nullable=True),
            sa.Column("cumulative_cost_usd", sa.Float(), nullable=True),
            sa.Column("source", sa.String(32), nullable=False),
            sa.PrimaryKeyConstraint("workspace_id", "conversation_id", "id"),
        )
        op.create_index(
            "ix_session_usage_snapshots_conv_time",
            "session_usage_snapshots",
            ["workspace_id", "conversation_id", "recorded_at_ms", "id"],
            unique=False,
        )

    if not inspector.has_table("session_wait_transitions"):
        op.create_table(
            "session_wait_transitions",
            sa.Column("workspace_id", sa.BigInteger(), nullable=False),
            sa.Column("conversation_id", Uuid16(), nullable=False),
            sa.Column("id", Uuid16(), nullable=False),
            sa.Column("started_at_ms", sa.BigInteger(), nullable=False),
            sa.Column("ended_at_ms", sa.BigInteger(), nullable=True),
            sa.Column("wait_kind", sa.String(32), nullable=False),
            sa.Column("target_id", sa.String(256), nullable=True),
            sa.Column("wake_trigger", sa.String(128), nullable=True),
            sa.Column("detail", sa.String(512), nullable=True),
            sa.PrimaryKeyConstraint("workspace_id", "conversation_id", "id"),
        )
        op.create_index(
            "ix_session_wait_transitions_conv_time",
            "session_wait_transitions",
            ["workspace_id", "conversation_id", "started_at_ms", "id"],
            unique=False,
        )


def downgrade() -> None:
    """Drop ``session_wait_transitions`` and ``session_usage_snapshots``."""
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if inspector.has_table("session_wait_transitions"):
        existing_indexes = {
            ix["name"]
            for ix in inspector.get_indexes("session_wait_transitions")
            if ix.get("name")
        }
        if "ix_session_wait_transitions_conv_time" in existing_indexes:
            op.drop_index(
                "ix_session_wait_transitions_conv_time",
                table_name="session_wait_transitions",
            )
        op.drop_table("session_wait_transitions")

    if inspector.has_table("session_usage_snapshots"):
        existing_indexes = {
            ix["name"] for ix in inspector.get_indexes("session_usage_snapshots") if ix.get("name")
        }
        if "ix_session_usage_snapshots_conv_time" in existing_indexes:
            op.drop_index(
                "ix_session_usage_snapshots_conv_time",
                table_name="session_usage_snapshots",
            )
        op.drop_table("session_usage_snapshots")
