"""Cheaper bulk reads than the ORM's defaults.

:func:`fetch_rows` reads many small rows without handing the GIL back for each
one, and :func:`fetch_with_map` reads a row, its one-to-one extension and its
key/value map in one PostgreSQL statement, without building ORM entities.

Python's ``sqlite3`` releases the GIL around every row step. While another
thread is busy, winning it back takes up to one interpreter switch interval
(5 ms), so a few hundred rows that take 1 ms on an idle server take seconds on
a busy one. Aggregated in SQL, the same rows cross in a single step.
"""

from __future__ import annotations

import functools
import json
from types import SimpleNamespace
from typing import Any

from sqlalchemy import ColumnElement, LargeBinary, Select, case, func, inspect, select
from sqlalchemy.orm import InstrumentedAttribute, Session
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


def reads_in_one_statement(session: Session) -> bool:
    """Whether :func:`fetch_with_map` can read through *session*."""
    return session.get_bind().dialect.name == "postgresql"


@functools.lru_cache(maxsize=32)
def _column_attributes(model: type, skip: frozenset[str]) -> tuple[tuple[str, Any], ...]:
    return tuple(
        (attribute.key, getattr(model, attribute.key))
        for attribute in inspect(model).column_attrs
        if attribute.key not in skip
    )


def fetch_with_map(
    session: Session,
    parent: type,
    extension: type,
    *,
    on: ColumnElement[bool],
    map_key: InstrumentedAttribute[str],
    map_value: InstrumentedAttribute[str],
    map_on: ColumnElement[bool],
    where: ColumnElement[bool],
    skip: frozenset[str] = frozenset(),
) -> list[tuple[SimpleNamespace, SimpleNamespace | None, dict[str, str]]]:
    """Read rows of *parent* with their *extension* row and key/value map.

    PostgreSQL only (see :func:`reads_in_one_statement`). Values pass through
    the columns' usual type conversions, so they match the ORM's. The records
    are plain objects outside the session's identity map: every call reads the
    database.

    :param on: Join condition from *parent* to *extension*.
    :param map_key: Key column of the map's table.
    :param map_value: Value column of the map's table.
    :param map_on: Condition tying a map row to its *parent* row.
    :param where: Which *parent* rows to read.
    :param skip: Attribute names of *extension* not to read.
    :returns: One ``(parent, extension, map)`` per row; *extension* is ``None``
        when its row is absent, and the map is empty when it has no rows.
    """
    parent_columns = _column_attributes(parent, frozenset())
    extension_columns = _column_attributes(extension, skip)
    pairs = (
        select(func.json_object_agg(map_key, map_value))
        .where(map_on)
        .correlate(parent)
        .scalar_subquery()
    )
    statement = (
        select(
            *(column.label(f"p_{name}") for name, column in parent_columns),
            *(column.label(f"e_{name}") for name, column in extension_columns),
            pairs.label("pairs"),
        )
        .select_from(parent)
        .outerjoin(extension, on)
        .where(where)
    )
    found = []
    split = len(parent_columns)
    for row in session.execute(statement):
        values = tuple(row)
        record = SimpleNamespace(
            **{
                name: value
                for (name, _), value in zip(parent_columns, values[:split], strict=True)
            }
        )
        joined = SimpleNamespace(
            **{
                name: value
                for (name, _), value in zip(extension_columns, values[split:-1], strict=True)
            }
        )
        # An absent extension row reads as all NULL, its primary key included.
        found.append((record, joined if joined.id is not None else None, values[-1] or {}))
    return found
