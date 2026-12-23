"""add scheduled_tasks.offline_failures

Revision ID: zk9d0e1f2a3b
Revises: zj8c9d0e1f2a
Create Date: 2026-12-23 00:00:00.000000

Counts a task's consecutive runs that found its host offline, so the store can
pause the task after three.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "zk9d0e1f2a3b"
down_revision: str | Sequence[str] | None = "zj8c9d0e1f2a"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _has_column() -> bool:
    columns = sa.inspect(op.get_bind()).get_columns("scheduled_tasks")
    return any(column["name"] == "offline_failures" for column in columns)


def upgrade() -> None:
    """Add ``offline_failures``, starting every task at zero."""
    if not _has_column():
        op.add_column(
            "scheduled_tasks",
            sa.Column("offline_failures", sa.SmallInteger(), nullable=False, server_default="0"),
        )


def downgrade() -> None:
    """Drop ``offline_failures``."""
    if _has_column():
        with op.batch_alter_table("scheduled_tasks") as batch:
            batch.drop_column("offline_failures")
