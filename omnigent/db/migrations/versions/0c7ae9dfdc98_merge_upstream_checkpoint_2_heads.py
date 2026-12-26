"""merge upstream checkpoint 2 heads

Revision ID: 0c7ae9dfdc98
Revises: 6f11a0d98172, ee81c62d5a8c
Create Date: 2026-12-26 11:55:51.888314
"""

from __future__ import annotations

from collections.abc import Sequence

# revision identifiers, used by Alembic.
revision: str = "0c7ae9dfdc98"
down_revision: str | Sequence[str] | None = ("6f11a0d98172", "ee81c62d5a8c")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
