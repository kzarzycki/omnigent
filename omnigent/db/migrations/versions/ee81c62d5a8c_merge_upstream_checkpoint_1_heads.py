"""merge upstream checkpoint 1 heads

Revision ID: ee81c62d5a8c
Revises: 2f989bb985f7, zm1f2a3b4c5d
Create Date: 2026-12-26 08:53:32.968877
"""

from __future__ import annotations

from collections.abc import Sequence

# revision identifiers, used by Alembic.
revision: str = "ee81c62d5a8c"
down_revision: str | tuple[str, ...] | None = ("2f989bb985f7", "zm1f2a3b4c5d")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
