"""add default_agent to hosts

Revision ID: zh6a7b8c9d0e
Revises: zg5a6b7c8d9e
Create Date: 2026-12-02 00:00:00.000000

Adds ``hosts.default_agent`` — an optional per-host default agent name or id
(e.g. ``"claude-cloud"``) reported by the host or set by the host's owner.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "zh6a7b8c9d0e"
down_revision: str | Sequence[str] | None = "zg5a6b7c8d9e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add the nullable ``default_agent`` column to ``hosts``."""
    with op.batch_alter_table("hosts") as batch_op:
        batch_op.add_column(sa.Column("default_agent", sa.String(128), nullable=True))


def downgrade() -> None:
    """Drop the ``default_agent`` column from ``hosts``."""
    with op.batch_alter_table("hosts") as batch_op:
        batch_op.drop_column("default_agent")
