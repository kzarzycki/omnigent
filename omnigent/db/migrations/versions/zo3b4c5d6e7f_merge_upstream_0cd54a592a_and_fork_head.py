"""Merge upstream 0cd54a592a76 schema head with the fork's head.

Revision ID: zo3b4c5d6e7f
Revises: 9c27d4e8b6a1, zn2a3b4c5d6e

Both parent revisions remain unchanged. Upgrade and downgrade only reconcile
Alembic's version rows; the merge itself changes no application schema or data.
"""

from __future__ import annotations

revision: str = "zo3b4c5d6e7f"
down_revision: tuple[str, ...] = ("9c27d4e8b6a1", "zn2a3b4c5d6e")
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    """Join the independently applied parent revisions."""


def downgrade() -> None:
    """Restore both parent version markers without undoing either schema."""
