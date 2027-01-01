"""Which member stands for a session family in project lists."""

from __future__ import annotations

from typing import Any

import pytest

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.session_families import project_families
from omnigent.stores.conversation_store import (
    CREATED_BY_SESSION_LABEL_KEY,
    PROJECT_IDENTITY_LABEL_KEY,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

_PROJECT_ID = "a" * 32


@pytest.mark.parametrize(
    ("head", "joined", "expected"),
    [
        # A worker heading a family yields to the person-made session nested beside it.
        ("worker", ["person"], "joined"),
        # A role session another session started still counts as the role, not as a worker.
        ("worker", ["role-created-by-agent"], "joined"),
    ],
)
def test_agent_created_sessions_head_a_family_only_without_a_person_made_member(
    db_uri: str, head: str, joined: list[str], expected: str
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    lead = store.create_conversation(project_id=_PROJECT_ID).id
    labels = {
        "person": {},
        "role-created-by-agent": {
            PROJECT_IDENTITY_LABEL_KEY: "role",
            CREATED_BY_SESSION_LABEL_KEY: lead,
        },
        "worker": {CREATED_BY_SESSION_LABEL_KEY: lead},
    }
    source = store.create_conversation(project_id=_PROJECT_ID, labels=labels[head])
    worker = store.create_conversation(
        project_id=_PROJECT_ID, labels={CREATED_BY_SESSION_LABEL_KEY: source.id}
    )
    store.add_new_sibling(source.id, worker.id, user_id=None)
    nested = [
        store.create_conversation(project_id=_PROJECT_ID, labels=labels[kind]) for kind in joined
    ]
    for member in nested:
        store.add_new_sibling(source.id, member.id, user_id=None)
    rows = [store.get_conversation(item.id) for item in (source, worker, *nested)]

    _, families = project_families(store, None, rows, None)

    expected_id = source.id if expected == "head" else nested[0].id
    assert {info.representative_id for info in families.values()} == {expected_id}
    assert not any(info.role_created for info in families.values())
    # The store moves and pins a family from the member the list names, and from no other.
    other = next(item.id for item in rows if item.id != expected_id)
    with pytest.raises(OmnigentError) as refused:
        store.set_family_pin(other, "1721760000000", user_id=None)
    assert refused.value.code is ErrorCode.CONFLICT
    store.set_family_pin(expected_id, "1721760000000", user_id=None)
    assert store.set_conversation_project(expected_id, "b" * 32)


@pytest.mark.parametrize(("creator_is_role", "role_created"), [(True, True), (False, False)])
def test_a_worker_left_heading_an_archived_role_family_is_marked_role_created(
    db_uri: str, creator_is_role: bool, role_created: bool
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    creator_labels = {PROJECT_IDENTITY_LABEL_KEY: "role"} if creator_is_role else {}
    creator = store.create_conversation(project_id=_PROJECT_ID, labels=creator_labels)
    worker = store.create_conversation(
        project_id=_PROJECT_ID, labels={CREATED_BY_SESSION_LABEL_KEY: creator.id}
    )
    store.add_new_sibling(creator.id, worker.id, user_id=None)
    store.update_conversation(creator.id, archived=True)

    _, families = project_families(store, None, [store.get_conversation(worker.id)], None)

    assert families[worker.id].representative_id == worker.id
    assert families[worker.id].role_created is role_created


def test_nesting_a_session_reads_only_fixed_label_keys(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.stores.conversation_store import sqlalchemy_store

    store = SqlAlchemyConversationStore(db_uri)
    notes = {f"note.{index}": "x" for index in range(30)}
    source = store.create_conversation(project_id=_PROJECT_ID, labels=notes)
    joining = store.create_conversation(project_id=_PROJECT_ID, labels=notes)
    reads: list[tuple[str, ...] | None] = []
    original = sqlalchemy_store._fetch_labels

    def recording(*args: Any, **kwargs: Any) -> Any:
        reads.append(kwargs.get("keys"))
        return original(*args, **kwargs)

    monkeypatch.setattr(sqlalchemy_store, "_fetch_labels", recording)

    store.set_session_nest(joining.id, source.id, user_id=None)

    assert reads and None not in reads
    assert store.get_conversation(joining.id).family_id == source.id


def test_try_project_families_cached_matches_head_selection_and_role_created(db_uri: str) -> None:
    """The cached summary fast path picks the same family head and role_created flag."""
    from omnigent.server.session_families import try_project_families_cached

    store = SqlAlchemyConversationStore(db_uri)
    lead = store.create_conversation(project_id=_PROJECT_ID).id
    worker_founder = store.create_conversation(
        project_id=_PROJECT_ID, title="worker", labels={CREATED_BY_SESSION_LABEL_KEY: lead}
    )
    person_joined = store.create_conversation(project_id=_PROJECT_ID, title="person")
    store.add_new_sibling(worker_founder.id, person_joined.id, user_id=None)

    role = store.create_conversation(
        project_id=_PROJECT_ID, title="role", labels={PROJECT_IDENTITY_LABEL_KEY: "role"}
    )
    role_worker = store.create_conversation(
        project_id=_PROJECT_ID,
        title="role-worker",
        labels={CREATED_BY_SESSION_LABEL_KEY: role.id},
    )
    store.add_new_sibling(role.id, role_worker.id, user_id=None)
    store.update_conversation(role.id, archived=True)

    rows = [
        store.get_conversation(item.id) for item in (worker_founder, person_joined, role_worker)
    ]
    assert all(row is not None for row in rows)
    loaded_rows = [row for row in rows if row is not None]

    # Warm the summary cache through project_families, then verify the cache-only path matches.
    _, expected = project_families(store, None, loaded_rows, None)
    cached = try_project_families_cached(store, None, loaded_rows, None)

    assert cached is not None
    assert cached[worker_founder.id].representative_id == person_joined.id
    assert cached[person_joined.id].representative_id == person_joined.id
    assert cached[worker_founder.id].role_created is False
    assert cached[role_worker.id].representative_id == role_worker.id
    assert cached[role_worker.id].role_created is True
    assert cached == expected


def test_split_database_family_summaries_preserve_labels_and_project_id(db_uri: str) -> None:
    """Split conversation/metadata engines select the same family head and role_created."""
    import sqlalchemy as sa

    joined_store = SqlAlchemyConversationStore(db_uri)
    role = joined_store.create_conversation(
        project_id=_PROJECT_ID, title="role", labels={PROJECT_IDENTITY_LABEL_KEY: "role"}
    )
    worker = joined_store.create_conversation(
        project_id=_PROJECT_ID, title="worker", labels={CREATED_BY_SESSION_LABEL_KEY: role.id}
    )
    joined_store.add_new_sibling(role.id, worker.id, user_id=None)
    joined_store.update_conversation(role.id, archived=True)

    worker_row = joined_store.get_conversation(worker.id)
    assert worker_row is not None
    _, joined_families = project_families(joined_store, None, [worker_row], None)

    split_store = SqlAlchemyConversationStore(db_uri)
    split_engine = sa.create_engine(db_uri)
    try:
        split_store._conv_engine = split_engine
        assert split_store._conv_engine is not split_store._engine
        split_store._family_summary_cache.clear()

        summaries = split_store.get_session_family_summaries([role.id])[role.id]
        by_id = {member.id: member for member in summaries}
        assert by_id[role.id].project_id == _PROJECT_ID
        assert by_id[role.id].labels == {PROJECT_IDENTITY_LABEL_KEY: "role"}
        assert by_id[worker.id].project_id == _PROJECT_ID
        assert by_id[worker.id].labels == {CREATED_BY_SESSION_LABEL_KEY: role.id}

        split_store._family_summary_cache.clear()
        _, split_families = project_families(split_store, None, [worker_row], None)
    finally:
        split_engine.dispose()

    assert split_families == joined_families
    assert split_families[worker.id].representative_id == worker.id
    assert split_families[worker.id].role_created is True


@pytest.mark.parametrize("split_db", [False, True])
def test_family_summary_project_id_prevents_cross_project_role_created(
    db_uri: str, split_db: bool
) -> None:
    """Family summaries carry project_id so role_created stays False across different projects."""
    import sqlalchemy as sa

    from omnigent.db.db_models import SqlConversationMetadata

    other_project = "b" * 32
    base_store = SqlAlchemyConversationStore(db_uri)
    role = base_store.create_conversation(
        project_id=_PROJECT_ID, title="role", labels={PROJECT_IDENTITY_LABEL_KEY: "role"}
    )
    worker = base_store.create_conversation(
        project_id=_PROJECT_ID, title="worker", labels={CREATED_BY_SESSION_LABEL_KEY: role.id}
    )
    base_store.add_new_sibling(role.id, worker.id, user_id=None)
    base_store.update_conversation(role.id, archived=True)

    # Place worker in a different project so role_created requires matching project_id.
    with base_store._session("test_update_worker_project") as session:
        session.execute(
            sa.update(SqlConversationMetadata)
            .where(SqlConversationMetadata.id == worker.id)
            .values(project_id=other_project)
        )

    store = SqlAlchemyConversationStore(db_uri)
    split_engine = sa.create_engine(db_uri) if split_db else None
    try:
        if split_engine is not None:
            store._conv_engine = split_engine
            assert store._conv_engine is not store._engine
        store._family_summary_cache.clear()

        summaries = store.get_session_family_summaries([role.id])[role.id]
        assert {member.id: member.project_id for member in summaries} == {
            role.id: _PROJECT_ID,
            worker.id: other_project,
        }

        worker_row = store.get_conversation(worker.id)
        assert worker_row is not None
        store._family_summary_cache.clear()
        _, families = project_families(store, None, [worker_row], None)
    finally:
        if split_engine is not None:
            split_engine.dispose()

    assert families[worker.id].representative_id == worker.id
    assert families[worker.id].role_created is False
