"""What each kind of write tells the session-updates stream."""

from __future__ import annotations

import pytest
from sqlalchemy import delete, insert, or_, select, text, update

from omnigent.db import change_tracking
from omnigent.db.db_models import (
    SqlConversation,
    SqlConversationLabel,
    SqlConversationMetadata,
    SqlPolicy,
)
from omnigent.db.utils import get_or_create_engine

_ONE, _TWO, _THREE = ("1" * 32, "2" * 32, "3" * 32)


@pytest.fixture(autouse=True)
def tracking() -> None:
    change_tracking.install_change_tracking()


def _changed(sequence: int, *, family: bool = False) -> list[str]:
    return [
        sid
        for sid in (_ONE, _TWO, _THREE)
        if change_tracking.changed_since(sequence, [sid], family=family)
    ]


def _run(db_uri: str, statement: object, parameters: object = None) -> int:
    sequence = change_tracking.settled_sequence(0)
    with get_or_create_engine(db_uri).begin() as connection:
        connection.execute(statement, parameters)  # type: ignore[call-overload]
    return sequence


def _label(session_id: str) -> dict[str, object]:
    return {
        "workspace_id": 0,
        "conversation_id": session_id,
        "key": "k",
        "value": "v",
        "updated_at": 0,
    }


@pytest.mark.parametrize(
    ("statement", "expected"),
    [
        (insert(SqlConversationLabel).values([_label(_ONE), _label(_TWO)]), [_ONE, _TWO]),
        (
            delete(SqlConversationLabel).where(
                SqlConversationLabel.conversation_id.in_([_ONE, _THREE])
            ),
            [_ONE, _THREE],
        ),
        (
            update(SqlConversationMetadata)
            .where(SqlConversationMetadata.workspace_id == 0, SqlConversationMetadata.id == _TWO)
            .values(workspace="/tmp/x"),
            [_TWO],
        ),
        # No bound on the session: any row may have changed.
        (update(SqlConversationMetadata).values(workspace="/tmp/x"), [_ONE, _TWO, _THREE]),
        (
            delete(SqlConversationLabel).where(
                or_(
                    SqlConversationLabel.conversation_id == _ONE,
                    SqlConversationLabel.key == "k",
                )
            ),
            [_ONE, _TWO, _THREE],
        ),
        (
            delete(SqlConversationLabel).where(
                SqlConversationLabel.conversation_id.in_(select(SqlConversation.id))
            ),
            [_ONE, _TWO, _THREE],
        ),
        # Liveness alone, and tables no row is built from.
        (
            update(SqlConversationMetadata)
            .where(SqlConversationMetadata.runner_id == "r")
            .values(runner_last_seen=1),
            [],
        ),
        (delete(SqlPolicy), []),
        (text("DELETE FROM conversation_items WHERE conversation_id IS NULL"), []),
        (text("DELETE FROM comments WHERE conversation_id IS NULL"), [_ONE, _TWO, _THREE]),
    ],
)
def test_a_write_marks_the_sessions_it_names(
    db_uri: str, statement: object, expected: list[str]
) -> None:
    assert _changed(_run(db_uri, statement)) == expected


def test_title_and_membership_writes_reach_family_rows(db_uri: str) -> None:
    renamed = _run(
        db_uri, update(SqlConversation).where(SqlConversation.id == _ONE).values(title="t")
    )
    assert _changed(renamed, family=True) == [_ONE, _TWO, _THREE]
    touched = _run(
        db_uri, update(SqlConversation).where(SqlConversation.id == _ONE).values(updated_at=2)
    )
    assert _changed(touched, family=True) == [_ONE]


def test_nothing_is_published_for_a_rollback(db_uri: str) -> None:
    sequence = change_tracking.settled_sequence(0)
    with pytest.raises(RuntimeError), get_or_create_engine(db_uri).begin() as connection:
        connection.execute(insert(SqlConversationLabel).values(_label(_ONE)))
        raise RuntimeError("roll back")
    assert _changed(sequence) == []


def test_a_read_during_the_commit_is_superseded(db_uri: str) -> None:
    """A reader that samples between the two publishes still sees the change."""
    engine = get_or_create_engine(db_uri)
    connection = engine.connect()
    with connection.begin():
        connection.execute(insert(SqlConversationLabel).values(_label(_ONE)))
    during = change_tracking.settled_sequence(0)
    connection.close()
    assert _changed(during) == [_ONE]


def test_an_unsettled_sequence_predates_the_latest_write(db_uri: str) -> None:
    _run(db_uri, insert(SqlConversationLabel).values(_label(_TWO)))
    assert _changed(change_tracking.settled_sequence(60)) == [_TWO]
    assert _changed(change_tracking.settled_sequence(0)) == []
