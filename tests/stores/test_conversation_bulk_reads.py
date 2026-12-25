"""Store reads over many rows stay bounded in rows scanned and row steps."""

from __future__ import annotations

from typing import Any

from sqlalchemy import event

from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.host_store import HostStore


def test_running_host_sessions_never_read_the_hosts_idle_rows(
    conversation_store: SqlAlchemyConversationStore, db_uri: str
) -> None:
    """The hosts list counts running sessions without scanning every session of a host."""
    store = conversation_store
    host_id, other_host_id = "a" * 32, "b" * 32
    hosts = HostStore(db_uri)
    hosts.upsert_on_connect(host_id=host_id, name="host", user_id="local")
    hosts.upsert_on_connect(host_id=other_host_id, name="other", user_id="local")

    def _session(host: str, status: str) -> str:
        conv_id = store.create_conversation(host_id=host, workspace="/work").id
        store.set_session_live_status(conv_id, status)
        return conv_id

    running, waiting = _session(host_id, "running"), _session(host_id, "waiting")
    archived, elsewhere = _session(host_id, "running"), _session(other_host_id, "idle")
    store.update_conversation(archived, archived=True)
    idle = [_session(host_id, "idle") for _ in range(5)]

    queries: list[tuple[str, Any]] = []

    def _record(_conn: Any, _cursor: Any, statement: str, parameters: Any, *_a: Any) -> None:
        if "omnigent_conversation_metadata" in statement:
            queries.append((statement, parameters))

    event.listen(store._engine, "before_cursor_execute", _record)
    try:
        # Live status held in memory can run ahead of the stored one, hence the extra ids.
        found = store.list_unarchived_host_running_sessions(
            [host_id], extra_session_ids=[idle[0], running, elsewhere, archived]
        )
    finally:
        event.remove(store._engine, "before_cursor_execute", _record)

    assert sorted(found) == sorted(
        [
            (running, running, host_id, "running"),
            (waiting, waiting, host_id, "waiting"),
            (idle[0], idle[0], host_id, "idle"),
        ]
    )
    assert len(queries) == 2
    if store._engine.dialect.name == "sqlite":
        with store._engine.connect() as connection:
            by_status, by_id = (
                str(connection.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, params).all())
                for sql, params in queries
            )
        assert "INDEX ix_conversation_metadata_host_live_status" in by_status
        assert "host_id=? AND live_status=?" in by_status
        assert "workspace_id=? AND id=?" in by_id


def test_spawn_tree_usage_reads_a_large_tree_in_one_row_step(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Each fetched row can cost a GIL switch interval, so a tree must not cost one per member."""
    store = conversation_store
    root = store.create_conversation()
    members = {root.id: 1.0}
    for index in range(20):
        child = store.create_conversation(kind="sub_agent", parent_conversation_id=root.id)
        members[child.id] = float(index)
    for conv_id, cost in members.items():
        store.set_session_usage(conv_id, {"total_cost_usd": cost})

    statements: list[str] = []

    def _record(_conn: Any, _cursor: Any, statement: str, *_a: Any) -> None:
        statements.append(statement)

    event.listen(store._engine, "before_cursor_execute", _record)
    try:
        page = store.list_spawn_tree_usage(root.id, limit=500)
        children = store.list_child_conversation_ids_by_parent([root.id])[root.id]
    finally:
        event.remove(store._engine, "before_cursor_execute", _record)

    assert {row.id: row.session_usage["total_cost_usd"] for row in page.data} == members
    assert [row.id for row in page.data] == sorted(members)
    assert {row.parent_conversation_id for row in page.data} == {None, root.id}
    assert set(children) == set(members) - {root.id}
    # A budget gate must see spend recorded since the last read.
    store.set_session_usage(root.id, {"total_cost_usd": 99.0})
    fresh = store.list_spawn_tree_usage(root.id, limit=500).data
    assert {row.id: row.session_usage["total_cost_usd"] for row in fresh}[root.id] == 99.0
    if store._engine.dialect.name == "sqlite":
        assert len(statements) == 2
        assert all("json_group_array" in statement for statement in statements)
