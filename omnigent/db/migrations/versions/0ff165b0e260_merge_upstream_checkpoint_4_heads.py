"""merge upstream checkpoint 4 heads

Revision ID: 0ff165b0e260
Revises: 2655e8effb1d, c41f7a92d5b6
Create Date: 2026-12-26 17:04:28.491543
"""

from __future__ import annotations

from collections.abc import Sequence

# revision identifiers, used by Alembic.
revision: str = "0ff165b0e260"  # pragma: allowlist secret
down_revision: tuple[str, ...] | str | None = (
    "2655e8effb1d",  # pragma: allowlist secret
    "c41f7a92d5b6",  # pragma: allowlist secret
)
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
