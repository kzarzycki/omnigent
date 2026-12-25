"""``omni.pr`` keeps what it holds when a PR is linked, and reads back as the sweep needs it."""

from __future__ import annotations

import pytest

from omnigent.server.session_pr_label import linked_pull_requests, update_pr_label
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

_URL = "https://github.com/Acme/App/pull/7"


@pytest.fixture
def store(db_uri: str) -> SqlAlchemyConversationStore:
    return SqlAlchemyConversationStore(db_uri)


def _session(store: SqlAlchemyConversationStore, value: str | None, **labels: str) -> str:
    held = labels if value is None else {"omni.pr": value, **labels}
    return store.create_conversation(labels=held).id


def _label(store: SqlAlchemyConversationStore, session_id: str) -> str | None:
    conversation = store.get_conversation(session_id, use_cache=False)
    assert conversation is not None
    return conversation.labels.get("omni.pr")


@pytest.mark.parametrize(
    ("held", "url", "expected"),
    [
        (None, _URL, "Acme/App#7"),
        (None, f"{_URL}/files", "Acme/App#7"),
        ("o/r#1", _URL, "o/r#1,Acme/App#7"),
        ("o/r#1, o/r#2", _URL, "o/r#1,o/r#2,Acme/App#7"),
        ("12", _URL, "12,Acme/App#7"),
        ("acme/app#7,o/r#1", _URL, "acme/app#7,o/r#1"),
        ("Acme/App#77", _URL, "Acme/App#77,Acme/App#7"),
        (
            "o/r#1",
            "https://gitlab.com/o/r/-/merge_requests/2",
            "o/r#1,https://gitlab.com/o/r/-/merge_requests/2",
        ),
        ("o/r#1", "not a url", "o/r#1"),
    ],
)
def test_linking_adds_the_pr_and_keeps_the_rest(store, held, url, expected) -> None:
    session_id = _session(store, held)
    for _ in range(2):
        update_pr_label(store, session_id, url, linked=True)
        assert _label(store, session_id) == expected


def test_a_bare_number_in_the_sessions_repository_is_the_same_pr(store) -> None:
    session_id = _session(store, "7", **{"omni.repo": "acme/app"})
    update_pr_label(store, session_id, _URL, linked=True)
    assert _label(store, session_id) == "7"


@pytest.mark.parametrize(
    ("held", "expected"),
    [
        ("Acme/App#7", None),
        ("o/r#1,acme/app#7,later", "o/r#1,later"),
        ("o/r#1, o/r#2", "o/r#1, o/r#2"),
        (None, None),
    ],
)
def test_unlinking_takes_only_that_pr_out(store, held, expected) -> None:
    session_id = _session(store, held)
    update_pr_label(store, session_id, _URL, linked=False)
    assert _label(store, session_id) == expected


@pytest.mark.parametrize("length", [240, 253, 255, 256])
def test_a_list_with_no_room_reads_as_incomplete(store, length) -> None:
    held = "o/r#1,o/" + "r" * (length - 10) + "#2"
    assert len(held) == length
    session_id = _session(store, held)
    for _ in range(2):
        update_pr_label(
            store, session_id, f"https://github.com/acme/{'a' * 20}/pull/7", linked=True
        )
        value = _label(store, session_id)
        assert value is not None and value.startswith(held)
        assert "acme" not in value
        assert linked_pull_requests({"omni.pr": value}) is None


def test_a_concurrent_link_is_not_lost(store, monkeypatch) -> None:
    session_id = _session(store, "o/r#1")
    real = store.replace_label_if
    writes: list[str | None] = []

    def raced(conversation_id: str, key: str, **change: str | None) -> bool:
        if not writes:
            store.set_labels(conversation_id, {key: "o/r#1,o/r#2"})
        writes.append(change["value"])
        return real(conversation_id, key, **change)

    monkeypatch.setattr(store, "replace_label_if", raced)
    update_pr_label(store, session_id, _URL, linked=True)
    assert _label(store, session_id) == "o/r#1,o/r#2,Acme/App#7"


def test_a_session_without_the_label_has_no_prs() -> None:
    assert linked_pull_requests({}) == []
