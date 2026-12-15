"""add pr_watches and pr_watch_deliveries

Revision ID: zj8c9d0e1f2a
Revises: zi7b8c9d0e1f
Create Date: 2026-12-15 00:00:00.000000

Adds ``pr_watches`` (a session's subscriptions to generic linked-PR events)
and ``pr_watch_deliveries`` (the durable outbox of wakes they produce). Both
follow DBSPEC R032: no database-enforced foreign keys and workspace-scoped
composite primary keys.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from omnigent.db.db_models import Uuid16

revision: str = "zj8c9d0e1f2a"
down_revision: str | Sequence[str] | None = "zi7b8c9d0e1f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create ``pr_watches`` and ``pr_watch_deliveries``."""
    inspector = sa.inspect(op.get_bind())

    if not inspector.has_table("pr_watches"):
        op.create_table(
            "pr_watches",
            sa.Column("workspace_id", sa.BigInteger(), nullable=False),
            sa.Column("session_id", Uuid16(), nullable=False),
            sa.Column("pr_url", sa.String(255), nullable=False),
            sa.Column("provider", sa.String(32), nullable=False),
            sa.Column("repository", sa.String(255), nullable=False),
            sa.Column("pr_number", sa.Integer(), nullable=False),
            sa.Column("events_json", sa.Text(), nullable=False),
            sa.Column("label_filter", sa.String(255), nullable=True),
            sa.Column("etag", sa.Text(), nullable=True),
            sa.Column("last_snapshot_json", sa.Text(), nullable=True),
            sa.Column("created_at", sa.BigInteger(), nullable=False),
            sa.Column("updated_at", sa.BigInteger(), nullable=False),
            sa.PrimaryKeyConstraint("workspace_id", "session_id", "pr_url"),
        )
        op.create_index(
            "ix_pr_watches_pr_url",
            "pr_watches",
            ["workspace_id", "pr_url", "session_id"],
            unique=False,
        )

    if not inspector.has_table("pr_watch_deliveries"):
        op.create_table(
            "pr_watch_deliveries",
            sa.Column("workspace_id", sa.BigInteger(), nullable=False),
            sa.Column("session_id", Uuid16(), nullable=False),
            sa.Column("pr_url", sa.String(255), nullable=False),
            sa.Column("event_key", sa.String(190), nullable=False),
            sa.Column("event_type", sa.String(32), nullable=False),
            sa.Column("payload_json", sa.Text(), nullable=False),
            sa.Column("message_text", sa.Text(), nullable=False),
            sa.Column("state", sa.String(16), nullable=False),
            sa.Column("due_at", sa.BigInteger(), nullable=False),
            sa.Column("attempts", sa.Integer(), nullable=False),
            sa.Column("lease_until", sa.BigInteger(), nullable=True),
            sa.Column("message_stable_id", sa.String(32), nullable=True),
            sa.Column("created_at", sa.BigInteger(), nullable=False),
            sa.Column("updated_at", sa.BigInteger(), nullable=False),
            sa.PrimaryKeyConstraint("workspace_id", "session_id", "pr_url", "event_key"),
        )
        op.create_index(
            "ix_pr_watch_deliveries_state_due_at",
            "pr_watch_deliveries",
            ["state", "due_at", "workspace_id", "session_id", "pr_url", "event_key"],
            unique=False,
        )


def downgrade() -> None:
    """Drop ``pr_watch_deliveries`` and ``pr_watches``."""
    inspector = sa.inspect(op.get_bind())
    if inspector.has_table("pr_watch_deliveries"):
        op.drop_index("ix_pr_watch_deliveries_state_due_at", table_name="pr_watch_deliveries")
        op.drop_table("pr_watch_deliveries")
    if inspector.has_table("pr_watches"):
        op.drop_index("ix_pr_watches_pr_url", table_name="pr_watches")
        op.drop_table("pr_watches")
