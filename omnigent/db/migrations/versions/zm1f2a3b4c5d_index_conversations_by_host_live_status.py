"""Index a host's sessions by live status, for the hosts list's running counts.

The primary key is left out on purpose: holding ``id`` as well would make the index
cover by-id lookups of these columns, which SQLite then answers by scanning every
session of the workspace instead of seeking the primary key.

Deployment: additive; older application code ignores it. On PostgreSQL it
builds ``CONCURRENTLY`` so session writes continue during the build, and a
rerun keeps a valid index and rebuilds one a failed build left invalid.
"""

import sqlalchemy as sa
from alembic import op

revision = "zm1f2a3b4c5d"
down_revision = "zl0e1f2a3b4c"
branch_labels = None
depends_on = None

_INDEX = "ix_conversation_metadata_host_live_status"
_TABLE = "omnigent_conversation_metadata"
_COLUMNS = ["workspace_id", "host_id", "live_status"]


def upgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        op.create_index(_INDEX, _TABLE, _COLUMNS)
        return
    # CONCURRENTLY can't run in a transaction; autocommit lets writers proceed.
    with op.get_context().autocommit_block():
        # A failed concurrent build leaves an INVALID index that IF NOT EXISTS would keep.
        # Match it only on the table this connection resolves, never a same-named index elsewhere.
        invalid = (
            op.get_bind()
            .execute(
                sa.text(
                    "SELECT i.indexrelid::regclass::text FROM pg_index i "
                    "JOIN pg_class c ON c.oid = i.indexrelid "
                    "WHERE i.indrelid = to_regclass(:table) AND c.relname = :name "
                    "AND NOT i.indisvalid"
                ),
                {"table": _TABLE, "name": _INDEX},
            )
            .scalar()
        )
        if invalid:
            op.execute(f"DROP INDEX CONCURRENTLY {invalid}")
        op.execute(
            f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {_INDEX} ON {_TABLE} ({', '.join(_COLUMNS)})"
        )


def downgrade() -> None:
    op.drop_index(_INDEX, table_name=_TABLE)
