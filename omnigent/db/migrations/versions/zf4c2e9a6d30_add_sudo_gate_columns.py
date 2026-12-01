"""Add sudo-gate columns to hosts and approval_grants.

Revision ID: zf4c2e9a6d30
Revises: ze3b1d8f5c29
Create Date: 2026-11-30 00:00:00.000000

Adds ``hosts.osudo_token_hash`` for dedicated least-privilege ``omnigent-sudo-gate``
authentication, widens ``approval_grants.signed_token`` to ``Text``, and adds
nullable ``approval_grants.exec_constraints_json`` for structured ``sudo`` grant
claims (``hid``, ``argv``, ``cwd``, ``ruid``, ``rgid``).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "zf4c2e9a6d30"
down_revision: str | None = "ze3b1d8f5c29"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if inspector.has_table("hosts"):
        host_cols = {col["name"] for col in inspector.get_columns("hosts")}
        if "osudo_token_hash" not in host_cols:
            with op.batch_alter_table("hosts") as batch_op:
                batch_op.add_column(sa.Column("osudo_token_hash", sa.String(64), nullable=True))

    if inspector.has_table("approval_grants"):
        grant_cols = {col["name"] for col in inspector.get_columns("approval_grants")}
        with op.batch_alter_table("approval_grants") as batch_op:
            batch_op.alter_column(
                "signed_token",
                existing_type=sa.String(2048),
                type_=sa.Text(),
                existing_nullable=False,
            )
            if "exec_constraints_json" not in grant_cols:
                batch_op.add_column(sa.Column("exec_constraints_json", sa.Text(), nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if inspector.has_table("approval_grants"):
        grant_cols = {col["name"] for col in inspector.get_columns("approval_grants")}
        with op.batch_alter_table("approval_grants") as batch_op:
            if "exec_constraints_json" in grant_cols:
                batch_op.drop_column("exec_constraints_json")
            batch_op.alter_column(
                "signed_token",
                existing_type=sa.Text(),
                type_=sa.String(2048),
                existing_nullable=False,
            )

    if inspector.has_table("hosts"):
        host_cols = {col["name"] for col in inspector.get_columns("hosts")}
        if "osudo_token_hash" in host_cols:
            with op.batch_alter_table("hosts") as batch_op:
                batch_op.drop_column("osudo_token_hash")
