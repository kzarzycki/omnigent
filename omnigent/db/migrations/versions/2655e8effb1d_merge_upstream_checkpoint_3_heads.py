"""merge upstream checkpoint 3 heads

Revision ID: 2655e8effb1d
Revises: 0c7ae9dfdc98, oe1a2b3c4d5f
Create Date: 2026-12-26 14:53:26.160129
"""

from __future__ import annotations

from collections.abc import Sequence

# revision identifiers, used by Alembic.
revision: str = "2655e8effb1d"  # pragma: allowlist secret
down_revision: tuple[str, ...] | str | None = (
    "0c7ae9dfdc98",  # pragma: allowlist secret
    "oe1a2b3c4d5f",  # pragma: allowlist secret
)
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
