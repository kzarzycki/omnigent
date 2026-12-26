"""The hot session routes and ``bulk_read`` on a real PostgreSQL.

Skipped unless ``OMNIGENT_TEST_DB_URI`` points at PostgreSQL, as CI's
``stores-postgres`` lane does. Locally::

    OMNIGENT_TEST_DB_URI=postgresql+psycopg://postgres@localhost:5432/omnigent_root \
        pytest tests/db/test_bulk_read_postgres.py -s

``-s`` prints SQL statements, pool checkouts, CPU and wall time per route.
"""

from __future__ import annotations

import dataclasses
import threading
import uuid
from pathlib import Path
from typing import Any

import pytest

from omnigent.db.db_models import SqlConversationLabel, SqlConversationMetadata
from omnigent.db.utils import shared_read_scope
from omnigent.runtime.policies import builder
from omnigent.session_import import IMPORT_SOURCE_LABEL_KEY
from omnigent.session_recovery import RECOVERY_LABEL_PREFIX
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.conversation_store import FORK_SOURCE_LABEL_KEY
from omnigent.stores.conversation_store import sqlalchemy_store as conversation_store_module
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests.server.test_hot_route_reads import (
    cold_caches,
    hot_client,
    test_a_low_report_never_undoes_spend_a_warm_cache_missed,
    test_a_revoked_guest_is_refused_on_the_next_request,
    test_a_session_agent_reports_a_session_that_uses_it,
    test_a_state_write_keeps_what_was_stored_beside_the_policy_state,
    test_access_revoked_during_the_upload_is_refused,
    test_concurrent_state_and_plan_writes_lose_neither,
    test_hot_routes_stay_within_their_database_budget,
    test_policy_decisions_count_every_call_and_see_other_writers,
    test_usage_events_publish_the_tree_as_it_is_now,
)

# These run on SQLite in their own module; collecting them here covers PostgreSQL.
__all__ = [
    "cold_caches",
    "hot_client",
    "test_a_low_report_never_undoes_spend_a_warm_cache_missed",
    "test_a_revoked_guest_is_refused_on_the_next_request",
    "test_a_session_agent_reports_a_session_that_uses_it",
    "test_a_state_write_keeps_what_was_stored_beside_the_policy_state",
    "test_access_revoked_during_the_upload_is_refused",
    "test_concurrent_state_and_plan_writes_lose_neither",
    "test_hot_routes_stay_within_their_database_budget",
    "test_policy_decisions_count_every_call_and_see_other_writers",
    "test_usage_events_publish_the_tree_as_it_is_now",
]

pytestmark = pytest.mark.usefixtures("cold_caches")


@pytest.fixture(autouse=True)
def postgres_only(db_uri: str) -> None:
    if not db_uri.startswith("postgresql"):
        pytest.skip("needs OMNIGENT_TEST_DB_URI=postgresql+psycopg://...")


def test_one_statement_read_matches_the_orm_and_sqlite(
    db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """NULLs, compressed text, UUIDs, labels and absent rows read the same every way."""
    full, bare, orphan = (uuid.UUID(int=n).hex for n in (1, 2, 3))

    def _seed(store: SqlAlchemyConversationStore) -> None:
        store.create_conversation(
            conversation_id=full, title="full", agent_id=uuid.UUID(int=9).hex
        )
        store.create_conversation(conversation_id=bare)
        store.create_conversation(conversation_id=orphan)
        store.set_labels(full, {"team": "core", "empty": ""})
        store.set_host_id(full, uuid.UUID(int=7).hex, workspace="/tmp/work", git_branch="main")
        with store._session("seed_blobs") as session:
            hidden = SqlConversationLabel(
                workspace_id=0,
                conversation_id=full,
                key=f"{RECOVERY_LABEL_PREFIX}hidden",
                value="1",
                updated_at=0,
            )
            session.add(hidden)
            meta = session.get(SqlConversationMetadata, (0, full))
            meta.inference_snapshot = '{"models": ["' + "m" * 500 + '"]}'
            meta.terminal_launch_args = '["--flag"]'
            meta.session_usage = '{"input_tokens": 3, "by_model": {"m": {"input_tokens": 3}}}'
            meta.pull_requests = '{"prs": [], "synced_at": 1.0}'
        with store._session("drop_metadata") as session:
            session.delete(session.get(SqlConversationMetadata, (0, orphan)))

    def _read(store: SqlAlchemyConversationStore) -> dict[str, dict[str, Any]]:
        documents: dict[str, str | None] = {}
        missing = uuid.UUID(int=4).hex
        found = store.get_conversations(
            [full, bare, orphan, missing], pull_request_documents=documents
        )
        assert found == {
            cid: store.get_conversation(cid, use_cache=False) for cid in (full, bare, orphan)
        }
        assert store.get_conversation(missing) is None
        assert store.get_conversations([]) == {}
        assert documents[full] == '{"prs": [], "synced_at": 1.0}'
        assert documents[bare] is None and orphan not in documents
        return {
            cid: {
                key: value
                for key, value in dataclasses.asdict(conv).items()
                if key not in ("created_at", "updated_at")
            }
            for cid, conv in found.items()
        }

    postgres = SqlAlchemyConversationStore(db_uri)
    _seed(postgres)
    joined = _read(postgres)
    assert joined[full]["labels"] == {"team": "core", "empty": ""}
    assert joined[orphan]["labels"] == {} and joined[bare]["terminal_launch_args"] is None

    with monkeypatch.context() as patch:
        patch.setattr(conversation_store_module, "reads_in_one_statement", lambda _session: False)
        assert _read(postgres) == joined

    sqlite = SqlAlchemyConversationStore(f"sqlite:///{tmp_path}/parity.db")
    _seed(sqlite)
    assert _read(sqlite) == joined


def test_one_statement_connectivity_matches_the_two_statement_read(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    forked, imported, plain = (store.create_conversation().id for _ in range(3))
    store.set_labels(forked, {FORK_SOURCE_LABEL_KEY: "x", "team": "core"})
    store.set_labels(imported, {IMPORT_SOURCE_LABEL_KEY: "y"})
    ids = [forked, imported, plain, uuid.UUID(int=4).hex]

    joined = store.get_session_connectivity(ids, use_cache=False)
    assert [(c.needs_workspace, c.imported) for c in (joined[i] for i in ids[:3])] == [
        (True, False),
        (False, True),
        (False, False),
    ]
    assert ids[3] not in joined
    monkeypatch.setattr(conversation_store_module, "reads_in_one_statement", lambda _s: False)
    assert store.get_session_connectivity(ids, use_cache=False) == joined


def test_a_shared_read_scope_sees_what_other_writers_commit(db_uri: str) -> None:
    """Policy reads must not be served from an identity map or an older snapshot."""
    store = SqlAlchemyConversationStore(db_uri)
    sid = store.create_conversation().id

    def _write() -> None:
        store.set_labels(sid, {"gate": "closed"})
        store.set_session_usage(sid, {"total_cost_usd": 9.0})

    with shared_read_scope():
        before = store.get_conversation(sid, use_cache=False)
        assert before is not None and before.labels == {}
        writer = threading.Thread(target=_write)
        writer.start()
        writer.join()
        after = store.get_conversation(sid, use_cache=False)
        assert after is not None
        assert after.labels == {"gate": "closed"}
        assert after.session_usage == {"total_cost_usd": 9.0}
        assert store.get_conversations([sid])[sid].labels == {"gate": "closed"}


def test_one_statement_policy_tree_matches_the_stepwise_read(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every member's usage and both full rows, whatever is archived, missing or nested."""
    store = SqlAlchemyConversationStore(db_uri)
    root = store.create_conversation(title="root").id
    child, sibling, grandchild = (
        store.create_conversation(parent_conversation_id=parent, kind="sub_agent", title=title).id
        for parent, title in ((root, "helper:a"), (root, "helper:b"), (None, "other"))
    )
    nested = store.create_conversation(
        parent_conversation_id=child, kind="sub_agent", title="helper:c"
    ).id
    store.set_labels(child, {"team": "core"})
    store.set_session_state(child, {"count": 2})
    # Long enough to be stored compressed, with text JSON must escape.
    models = {f'mo"del \\ é {n}': {"input_tokens": n} for n in range(60)}
    store.set_session_usage(child, {"total_cost_usd": 1.5, "by_model": models})
    store.set_session_usage(nested, {"total_cost_usd": 0.25})
    store.update_conversation(sibling, archived=True)
    with store._session("drop_metadata") as session:
        session.delete(session.get(SqlConversationMetadata, (0, sibling)))

    def _trees() -> list[Any]:
        return [
            dataclasses.replace(builder._load_policy_tree(sid, hint, store), state_document=None)
            for sid, hint in ((root, root), (child, root), (nested, root), (nested, grandchild))
        ]

    joined = _trees()
    assert store.read_policy_tree(child, root, limit=4) is not None
    assert [len(tree.usage_rows) for tree in joined] == [4] * 4
    assert joined[1].conversation.session_state == {"count": 2}
    assert {row.id: row.session_usage for row in joined[1].usage_rows}[child]["by_model"] == models
    with monkeypatch.context() as patch:
        patch.setattr(SqlAlchemyConversationStore, "read_policy_tree", lambda *_a, **_k: None)
        assert _trees() == joined

    # A larger tree, or a session that is gone, is left to the stepwise read.
    assert store.read_policy_tree(child, root, limit=3) is None
    missing = uuid.UUID(int=4).hex
    assert store.read_policy_tree(missing, root, limit=4) is None
    assert builder._load_policy_tree(missing, root, store).conversation is None


def test_a_session_read_with_its_agent_matches_the_separate_reads(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    agents = SqlAlchemyAgentStore(db_uri)
    template = agents.create(uuid.UUID(int=11).hex, "template", "bundles/template")
    own = store.create_session_with_agent(
        agent_id=uuid.UUID(int=12).hex,
        agent_name="own",
        agent_bundle_location="bundles/own",
        agent_description="Its own",
        labels={"team": "core"},
    ).conversation
    shared = store.create_conversation(agent_id=template.id)
    gone = store.create_conversation(agent_id=uuid.UUID(int=13).hex)
    unbound = store.create_conversation()

    for conv in (own, shared, gone, unbound):
        loaded = store.get_conversation_with_agent(conv.id)
        assert loaded.from_database
        assert loaded.conversation == store.get_conversation(conv.id, use_cache=False)
        expected = agents.get(conv.agent_id, use_cache=False) if conv.agent_id else None
        assert loaded.agent == expected
    assert store.get_conversation_with_agent(own.id).agent.session_id == own.id
    assert store.get_conversation_with_agent(uuid.UUID(int=4).hex).conversation is None

    # A cached row says so: its runner and host may be older than a liveness read's.
    monkeypatch.setenv("OMNIGENT_HOT_READ_CACHE_TTL_S", "60")
    warm = SqlAlchemyConversationStore(db_uri)
    assert warm.get_conversation_with_agent(own.id).from_database
    assert not warm.get_conversation_with_agent(own.id).from_database
