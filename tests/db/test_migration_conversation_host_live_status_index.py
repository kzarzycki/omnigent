"""The running-sessions lookup gets a reversible index, keeping existing rows."""

from importlib import import_module

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

_TABLE = "omnigent_conversation_metadata"
_INDEX = "ix_conversation_metadata_host_live_status"


def test_host_live_status_index_serves_the_running_lookup_only() -> None:
    migration = import_module(
        "omnigent.db.migrations.versions.zm1f2a3b4c5d_index_conversations_by_host_live_status"
    )
    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection, Operations.context(MigrationContext.configure(connection)):
        connection.execute(
            sa.text(
                f"CREATE TABLE {_TABLE} (workspace_id INTEGER, id BLOB, host_id BLOB, "
                "live_status INTEGER, PRIMARY KEY (workspace_id, id))"
            )
        )
        connection.execute(sa.text(f"INSERT INTO {_TABLE} VALUES (0, X'01', X'02', 2)"))
        migration.upgrade()

        def plan(where: str) -> str:
            query = f"SELECT id, host_id, live_status FROM {_TABLE} WHERE workspace_id = 0"
            return str(
                connection.execute(sa.text(f"EXPLAIN QUERY PLAN {query} AND {where}")).all()
            )

        assert f"INDEX {_INDEX} (workspace_id=? AND host_id=? AND live_status=?)" in plan(
            "host_id IN (X'02') AND live_status IN (2, 3)"
        )
        # By-id lookups keep seeking the primary key.
        assert "(workspace_id=? AND id=?)" in plan("id IN (X'01', X'03', X'04')")
        migration.downgrade()
        assert sa.inspect(connection).get_indexes(_TABLE) == []
        assert connection.execute(sa.text(f"SELECT count(*) FROM {_TABLE}")).scalar() == 1
    engine.dispose()
