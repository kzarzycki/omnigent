"""Merge upstream 4e6ae1395fc2 schema head with the fork's head.

Revision ID: zn2a3b4c5d6e
Revises: ab3860c1d2e3, ca0c0455121a

Both parent revisions remain unchanged. Upgrade and downgrade only reconcile
Alembic's version rows; the merge itself changes no application schema or data.
"""

from __future__ import annotations

revision: str = "zn2a3b4c5d6e"
down_revision: tuple[str, ...] = ("ab3860c1d2e3", "ca0c0455121a")
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    """Join the independently applied parent revisions."""


def downgrade() -> None:
    """Restore both parent version markers without undoing either schema."""
