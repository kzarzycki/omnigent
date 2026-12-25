"""Bulk reads return what a plain execute returns, in one row step on SQLite."""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator

import pytest
from sqlalchemy import Boolean, Column, Integer, MetaData, String, Table, event, select
from sqlalchemy.orm import Session
from sqlalchemy.types import LargeBinary

from omnigent.db.bulk_read import fetch_rows
from omnigent.db.compression import CompressedText
from omnigent.db.db_models import Uuid16
from omnigent.db.utils import get_or_create_engine

_metadata = MetaData()
_rows = Table(
    "bulk_read_rows",
    _metadata,
    Column("id", Uuid16, primary_key=True),
    Column("parent", Uuid16),
    Column("usage", CompressedText),
    Column("raw", LargeBinary),
    Column("name", String(64)),
    Column("position", Integer),
    Column("done", Boolean),
)


@pytest.fixture()
def session(db_uri: str) -> Iterator[Session]:
    engine = get_or_create_engine(db_uri)
    _metadata.create_all(engine)
    with Session(engine) as open_session:
        open_session.execute(
            _rows.insert(),
            [
                {
                    "id": uuid.UUID(int=index).hex,
                    "parent": uuid.UUID(int=1).hex if index % 2 else None,
                    "usage": json.dumps({"cost": index, "pad": "x" * 100}) if index % 3 else None,
                    "raw": b"" if index % 4 == 0 else (None if index % 4 == 1 else b"\x00\xff"),
                    "name": f'café "{index}"\n' if index % 5 else None,
                    "position": 100 - index,
                    "done": None if index % 7 == 0 else index % 2 == 0,
                }
                for index in range(1, 40)
            ],
        )
        open_session.commit()
        yield open_session
    _metadata.drop_all(engine)


def test_fetch_rows_matches_a_plain_execute(session: Session) -> None:
    """Every column type, NULL, empty blob and the row order survive aggregation."""
    ordered = select(_rows).order_by(_rows.c.position)
    for statement in (ordered, ordered.limit(7), ordered.where(_rows.c.position < 0)):
        plain = [tuple(row) for row in session.execute(statement)]
        assert fetch_rows(session, statement) == plain
    assert {type(row[-1]) for row in fetch_rows(session, ordered)} == {bool, type(None)}


def test_fetch_rows_steps_sqlite_once_per_query(session: Session) -> None:
    """Each row step releases the GIL, so the row count must not reach the cursor."""
    if session.get_bind().dialect.name != "sqlite":
        pytest.skip("only sqlite3 releases the GIL per row")
    fetched: list[int] = []

    def _count(conn: object, cursor: object, statement: str, *_: object) -> None:
        probe = session.connection().connection.cursor()
        probe.execute(statement, _[0])
        fetched.append(len(probe.fetchall()))

    engine = session.get_bind()
    event.listen(engine, "before_cursor_execute", _count)
    try:
        rows = fetch_rows(session, select(_rows.c.id, _rows.c.usage))
    finally:
        event.remove(engine, "before_cursor_execute", _count)
    assert len(rows) == 39
    assert fetched == [1]
