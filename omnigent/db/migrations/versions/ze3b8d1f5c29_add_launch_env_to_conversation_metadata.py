"""Add launch_env to conversation metadata.

Revision ID: ze3b8d1f5c29
Revises: zd2a9c7e4b18

Adds a nullable, compressed ``launch_env`` column to
``omnigent_conversation_metadata`` storing a JSON-encoded dict of per-session
environment variables applied when launching the session's harness process.

Additive with no default or backfill; older servers ignore the column.
Downgrade drops the column, discarding stored per-session launch environments.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "ze3b8d1f5c29"
down_revision: str | None = "zd2a9c7e4b18"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "omnigent_conversation_metadata"


def upgrade() -> None:
    """Add ``launch_env`` to ``omnigent_conversation_metadata``."""
    existing = {c["name"] for c in sa.inspect(op.get_bind()).get_columns(_TABLE)}
    if "launch_env" not in existing:
        op.add_column(_TABLE, sa.Column("launch_env", sa.LargeBinary(), nullable=True))


def downgrade() -> None:
    """Remove ``launch_env`` from ``omnigent_conversation_metadata``."""
    with op.batch_alter_table(_TABLE) as batch_op:
        batch_op.drop_column("launch_env")
