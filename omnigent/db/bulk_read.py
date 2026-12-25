"""Read many small rows without handing the GIL back for each one.

Python's ``sqlite3`` releases the GIL around every row step. While another
thread is busy, winning it back takes up to one interpreter switch interval
(5 ms), so a few hundred rows that take 1 ms on an idle server take seconds on
a busy one. Aggregated in SQL, the same rows cross in a single step.
"""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import LargeBinary, Select, case, func, select
from sqlalchemy.orm import Session
from sqlalchemy.types import TypeDecorator, TypeEngine


def _stored_as_bytes(column_type: TypeEngine[Any]) -> bool:
    stored = column_type.impl if isinstance(column_type, TypeDecorator) else column_type
    return isinstance(stored, LargeBinary)


def fetch_rows(session: Session, statement: Select[Any]) -> list[tuple[Any, ...]]:
    """Return every row of *statement*, with one GIL hand-off per query on SQLite.

    Meant for selects of a few narrow columns over many rows: the rows are held
    as one JSON string, and binary columns cross as hex. Row order follows the
    statement's ``ORDER BY``. Other databases execute *statement* unchanged.

    :param session: The open session to read through.
    :param statement: A select of plain columns, not ORM entities.
    :returns: One tuple per row, with the columns' usual Python values.
    """
    dialect = session.get_bind().dialect
    if dialect.name != "sqlite":
        return [tuple(row) for row in session.execute(statement)]
    source = statement.subquery()
    # hex() turns NULL into an empty string, so keep NULL apart from an empty blob.
    cells = [
        case((column.is_(None), None), else_=func.hex(column))
        if _stored_as_bytes(column.type)
        else column
        for column in source.c
    ]
    packed = session.execute(
        select(func.json_group_array(func.json_array(*cells))).select_from(source)
    ).scalar_one()
    columns = [
        (
            _stored_as_bytes(column.type),
            column.type.dialect_impl(dialect).result_processor(dialect, None),
        )
        for column in source.c
    ]
    rows: list[tuple[Any, ...]] = []
    for packed_row in json.loads(packed):
        values: list[Any] = []
        for value, (is_bytes, convert) in zip(packed_row, columns, strict=True):
            stored = bytes.fromhex(value) if is_bytes and value is not None else value
            values.append(stored if convert is None else convert(stored))
        rows.append(tuple(values))
    return rows
