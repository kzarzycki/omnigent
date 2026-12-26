"""merge upstream checkpoint 5 heads

Revision ID: c7cea21941c5
Revises: 0ff165b0e260, 3fd1939f09ed
Create Date: 2026-12-26 18:29:47.580003
"""

from __future__ import annotations

from collections.abc import Sequence

# revision identifiers, used by Alembic.
revision: str = "c7cea21941c5"  # pragma: allowlist secret
down_revision: str | Sequence[str] | None = (
    "0ff165b0e260",  # pragma: allowlist secret
    "3fd1939f09ed",  # pragma: allowlist secret
)
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
