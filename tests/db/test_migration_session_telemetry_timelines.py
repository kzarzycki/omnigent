"""Migration ``zi7b8c9d0e1f`` adds session usage snapshots and wait transitions tables."""

from __future__ import annotations

from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command

from omnigent.db.utils import _build_alembic_config, clear_engine_cache
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore


def _run(uri: str, engine: sa.Engine, action: str, revision: str) -> None:
    config = _build_alembic_config(uri)
    with engine.begin() as conn:
        config.attributes["connection"] = conn
        getattr(command, action)(config, revision)


def test_upgrade_downgrade_roundtrip_creates_and_drops_telemetry_tables(tmp_path: Path) -> None:
    uri = f"sqlite:///{tmp_path / 'telemetry.db'}"
    engine = sa.create_engine(uri)
    try:
        _run(uri, engine, "upgrade", "zi7b8c9d0e1f")
        inspector = sa.inspect(engine)
        tables = set(inspector.get_table_names())
        assert "session_usage_snapshots" in tables
        assert "session_wait_transitions" in tables

        assert inspector.get_pk_constraint("session_usage_snapshots")["constrained_columns"] == [
            "workspace_id",
            "conversation_id",
            "id",
        ]
        assert inspector.get_foreign_keys("session_usage_snapshots") == []
        usage_indexes = {
            ix["name"]: ix["column_names"]
            for ix in inspector.get_indexes("session_usage_snapshots")
        }
        assert usage_indexes["ix_session_usage_snapshots_conv_time"] == [
            "workspace_id",
            "conversation_id",
            "recorded_at_ms",
            "id",
        ]

        assert inspector.get_pk_constraint("session_wait_transitions")["constrained_columns"] == [
            "workspace_id",
            "conversation_id",
            "id",
        ]
        assert inspector.get_foreign_keys("session_wait_transitions") == []
        wait_indexes = {
            ix["name"]: ix["column_names"]
            for ix in inspector.get_indexes("session_wait_transitions")
        }
        assert wait_indexes["ix_session_wait_transitions_conv_time"] == [
            "workspace_id",
            "conversation_id",
            "started_at_ms",
            "id",
        ]

        _run(uri, engine, "downgrade", "zh6a7b8c9d0e")
        after_down = set(sa.inspect(engine).get_table_names())
        assert "session_usage_snapshots" not in after_down
        assert "session_wait_transitions" not in after_down

        _run(uri, engine, "upgrade", "zi7b8c9d0e1f")
        after_reup = set(sa.inspect(engine).get_table_names())
        assert "session_usage_snapshots" in after_reup
        assert "session_wait_transitions" in after_reup
    finally:
        engine.dispose()
        clear_engine_cache()


@pytest.mark.asyncio
async def test_delete_conversation_cleans_up_usage_and_wait_rows(tmp_path: Path) -> None:
    uri = f"sqlite:///{tmp_path / 'cleanup.db'}"
    store = SqlAlchemyConversationStore(uri)
    try:
        parent = store.create_conversation(title="parent")
        child = store.create_conversation(
            kind="sub_agent",
            title="worker:one",
            parent_conversation_id=parent.id,
        )
        other = store.create_conversation(title="other")

        store.record_usage_snapshot(
            parent.id, input_tokens=100, output_tokens=20, source="relay_turn"
        )
        store.record_usage_snapshot(
            child.id, input_tokens=50, output_tokens=10, source="relay_turn"
        )
        store.record_usage_snapshot(
            other.id, input_tokens=75, output_tokens=15, source="relay_turn"
        )

        store.record_wait_transition(parent.id, wait_kind="child_session", target_id=child.id)
        store.record_wait_transition(child.id, wait_kind="ci_queue", target_id="pr-1")
        store.record_wait_transition(other.id, wait_kind="user_or_pm")

        deleted = await store.delete_conversation(parent.id)
        assert deleted is True

        parent_usage, _, parent_total = store.list_usage_snapshots(parent.id)
        child_usage, _, child_total = store.list_usage_snapshots(child.id)
        other_usage, _, other_total = store.list_usage_snapshots(other.id)
        assert (parent_usage, parent_total) == ([], 0)
        assert (child_usage, child_total) == ([], 0)
        assert len(other_usage) == 1 and other_total == 1

        assert store.list_wait_transitions(parent.id)[0] == []
        assert store.list_wait_transitions(child.id)[0] == []
        assert len(store.list_wait_transitions(other.id)[0]) == 1
    finally:
        clear_engine_cache()
