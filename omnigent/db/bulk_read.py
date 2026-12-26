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
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any, NamedTuple

from sqlalchemy import (
    ColumnElement,
    Dialect,
    LargeBinary,
    ScalarSelect,
    Select,
    Subquery,
    case,
    func,
    inspect,
    select,
)
from sqlalchemy.dialects.postgresql import aggregate_order_by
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
    return _unpack_rows(json.loads(packed), source, dialect)


def _unpack_rows(
    packed_rows: list[list[Any]], source: Subquery, dialect: Dialect
) -> list[tuple[Any, ...]]:
    """Turn rows packed as JSON, with binary columns in hex, back into Python values."""
    columns = [
        (
            _stored_as_bytes(column.type),
            column.type.dialect_impl(dialect).result_processor(dialect, None),
        )
        for column in source.c
    ]
    rows: list[tuple[Any, ...]] = []
    for packed_row in packed_rows:
        values: list[Any] = []
        for value, (is_bytes, convert) in zip(packed_row, columns, strict=True):
            stored = bytes.fromhex(value) if is_bytes and value is not None else value
            values.append(stored if convert is None else convert(stored))
        rows.append(tuple(values))
    return rows


class PackedRows:
    """Rows of a side query carried in one column of another PostgreSQL statement.

    :param statement: A select of plain columns, not ORM entities, whose
        ordering column comes first; the rows keep that column's order.
    """

    def __init__(self, statement: Select[Any]) -> None:
        self._source = statement.subquery()

    def column(self) -> ScalarSelect[Any]:
        """Return the scalar subquery to select beside the other columns."""
        cells = [
            func.encode(column, "hex") if _stored_as_bytes(column.type) else column
            for column in self._source.c
        ]
        ordered = aggregate_order_by(func.json_build_array(*cells), self._source.c[0])
        return select(func.json_agg(ordered)).select_from(self._source).scalar_subquery()

    def rows(self, session: Session, value: list[list[Any]] | None) -> list[tuple[Any, ...]]:
        """Decode the *value* that :meth:`column` produced (NULL means no rows)."""
        return _unpack_rows(value or [], self._source, session.get_bind().dialect)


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


class JoinedRow(NamedTuple):
    """One row read by :func:`fetch_with_map`.

    The joined rows are plain records, typed ``Any`` because they stand in for
    the ORM rows whose attributes they carry.

    :param parent: The parent row's columns.
    :param extension: The extension row's, or ``None`` when it is absent.
    :param pairs: The key/value map, empty when it has no rows.
    :param reference: The referenced row's columns, or ``None`` when it is
        absent or was not asked for.
    :param extra: The value of the *extra* column, if one was asked for.
    """

    parent: Any
    extension: Any
    pairs: dict[str, str]
    reference: Any
    extra: Any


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
    reference: tuple[type, ColumnElement[bool]] | None = None,
    extra: ColumnElement[Any] | None = None,
) -> list[JoinedRow]:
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
    :param reference: Another model a *parent* row points at, and the join
        condition to its one row.
    :param extra: One more column to read per row.
    """
    parent_columns = _column_attributes(parent, frozenset())
    extension_columns = _column_attributes(extension, skip)
    reference_columns = _column_attributes(reference[0], frozenset()) if reference else ()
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
            *(column.label(f"r_{name}") for name, column in reference_columns),
            pairs.label("pairs"),
            *(() if extra is None else (extra.label("extra"),)),
        )
        .select_from(parent)
        .outerjoin(extension, on)
        .where(where)
    )
    if reference is not None:
        statement = statement.outerjoin(*reference)
    found = []
    for row in session.execute(statement):
        values = iter(tuple(row))
        record = _record(parent_columns, values)
        joined = _record(extension_columns, values)
        referenced = _record(reference_columns, values) if reference else None
        pairs_value = next(values)
        found.append(
            JoinedRow(
                parent=record,
                # An absent joined row reads as all NULL, its primary key included.
                extension=joined if joined.id is not None else None,
                pairs=pairs_value or {},
                reference=referenced if referenced and referenced.id is not None else None,
                extra=next(values, None),
            )
        )
    return found


def _record(columns: tuple[tuple[str, Any], ...], values: Iterator[Any]) -> SimpleNamespace:
    """Take the next value for each of *columns*."""
    return SimpleNamespace(**{name: next(values) for name, _ in columns})
