"""add scheduled_tasks.finding_mode

Revision ID: zl0e1f2a3b4c
Revises: zk9d0e1f2a3b
Create Date: 2026-12-25 00:00:00.000000

Says whether a run with nothing to report closes the task's open findings.
Every existing task gets ``event`` (1), which closes none.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "zl0e1f2a3b4c"
down_revision: str | Sequence[str] | None = "zk9d0e1f2a3b"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _has_column() -> bool:
    columns = sa.inspect(op.get_bind()).get_columns("scheduled_tasks")
    return any(column["name"] == "finding_mode" for column in columns)


def upgrade() -> None:
    """Add ``finding_mode``, starting every task at ``event``."""
    if not _has_column():
        op.add_column(
            "scheduled_tasks",
            sa.Column("finding_mode", sa.SmallInteger(), nullable=False, server_default="1"),
        )


def downgrade() -> None:
    """Drop ``finding_mode``."""
    if _has_column():
        with op.batch_alter_table("scheduled_tasks") as batch:
            batch.drop_column("finding_mode")
