"""Merge the fork's sudo-gate chain with the upstream workflow merge.

Revision ID: zg5a6b7c8d9e
Revises: ze3f4a5b6c7d, zf4c2e9a6d30
Create Date: 2026-12-01 00:00:00.000000

``ze3f4a5b6c7d`` joined upstream's chain to the fork chain; ``zf4c2e9a6d30``
landed on the fork chain afterwards. This merge leaves a single head.
"""

from __future__ import annotations

from collections.abc import Sequence

revision: str = "zg5a6b7c8d9e"
down_revision: str | Sequence[str] | None = ("ze3f4a5b6c7d", "zf4c2e9a6d30")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
