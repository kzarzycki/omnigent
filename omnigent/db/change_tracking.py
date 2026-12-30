"""Which sessions each committed database write touched.

``WS /v1/sessions/updates`` keeps one built row per watched session and
re-reads a row only when something it was built from changed. A listener on
every SQLAlchemy engine reads the written table and key from each statement, so
no write path has to remember to report itself. A write whose sessions cannot be
told from the statement (raw SQL, an unknown table, a filter on another column)
moves a global epoch, which makes every row stale.

Sequence numbers are published when the transaction starts to commit and again
once the connection is done with it: a read that runs between the two sees old
data with a sequence that the second publish supersedes.

Only writes made by this process are seen.
"""

from __future__ import annotations

import collections
import re
import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import event
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.pool import Pool
from sqlalchemy.sql import operators
from sqlalchemy.sql.dml import Delete, Insert, Update
from sqlalchemy.sql.elements import BinaryExpression, BindParameter, BooleanClauseList

from omnigent.util.uuid import normalize_uuid

# Execution option for a write that changes no data, such as a lock-taking no-op.
NO_ROW_CHANGE_OPTION = "omnigent_no_row_change"

# Tables whose rows make up a session-list row, with the column naming the session.
_SESSION_KEY_COLUMNS = {
    "conversations": "id",
    "omnigent_conversation_metadata": "id",
    "conversation_labels": "conversation_id",
    "comments": "conversation_id",
    "session_permissions": "conversation_id",
}

# Tables no session-list row is built from. Host status reaches rows through the
# hub's per-tick liveness check, so host writes are not here but below.
_UNLISTED_TABLES = frozenset(
    {
        "account_tokens",
        "approval_audit_events",
        "approval_grants",
        "connections",
        "conversation_items",
        "conversation_items_fts",
        "device_grants",
        "files",
        "inbox_items",
        "memories",
        "passkey_enrolment_codes",
        "policies",
        "pr_watch_deliveries",
        "pr_watches",
        "preferences",
        "scheduled_task_runs",
        "scheduled_task_shares",
        "scheduled_tasks",
        "session_journal_entries",
        "session_journal_heads",
        "session_role_aliases",
        "session_subscription_deliveries",
        "session_subscriptions",
        "session_supersessions",
        "session_usage_snapshots",
        "session_wait_transitions",
        "user_daily_cost",
        "user_passkeys",
        "workflow_shares",
        "workflows",
    }
)
# Unlisted until a delete, which may null or cascade into session rows.
_DELETE_ONLY_TABLES = frozenset({"hosts", "projects"})
# A new agent is bound to no session yet; editing or deleting one renames rows.
_INSERT_IGNORED_TABLES = frozenset({"agents"})

# Columns that only feed the per-tick liveness check.
_LIVENESS_COLUMNS = frozenset({"runner_last_seen"})
# Columns that pick a session family's representative, which other rows show.
_FAMILY_COLUMNS = frozenset({"title", "archived", "family_id"})

_MAX_SESSIONS = 50_000

_TEXT_NOISE = re.compile(r"^(?:\s|--[^\n]*\n|/\*.*?\*/)*", re.DOTALL)
_TEXT_KEYWORD = re.compile(r"[A-Za-z]+")
_TEXT_TARGET = re.compile(
    r"^(?:insert\s+(?:or\s+\w+\s+)?into|update|delete\s+from)\s+[\x60\"]?(\w+)", re.IGNORECASE
)
_TEXT_NON_WRITES = frozenset(
    {
        "begin",
        "commit",
        "rollback",
        "savepoint",
        "release",
        "pragma",
        "set",
        "show",
        "select",
        "create",
    }
)

_PENDING_KEY = "omnigent_pending_changes"
_REPUBLISH_KEY = "omnigent_republish_changes"


@dataclass
class _Changes:
    """What one transaction wrote."""

    sessions: set[str] = field(default_factory=set)
    everything: bool = False
    families: bool = False

    def merge(self, other: _Changes) -> None:
        self.sessions |= other.sessions
        self.everything |= other.everything
        self.families |= other.families

    def __bool__(self) -> bool:
        return self.everything or self.families or bool(self.sessions)


_lock = threading.Lock()
_sequence = 0
_everything_sequence = 0
_family_sequence = 0
# Publishes not yet older than a reader's settle time, and the newest that is.
_recent: collections.deque[tuple[float, int]] = collections.deque(maxlen=100_000)
_settled = [0]
# custom-lint: disable-next=workspace-scoped-cache -- ids are UUIDs; extra staleness is harmless
_session_sequences: dict[str, int] = {}


def settled_sequence(settle_s: float) -> int:
    """Return the latest sequence published at least *settle_s* ago.

    Sample it before reading rows. Stores invalidate their read caches just after
    a commit, so a row read right after a write may be the old one; reading with
    an older sequence makes the next pass read that row once more.
    """
    with _lock:
        horizon = time.monotonic() - settle_s
        while _recent and _recent[0][0] <= horizon:
            _settled[0] = _recent.popleft()[1]
        return _settled[0]


def changed_since(sequence: int, session_ids: Iterable[str], *, family: bool) -> bool:
    """Whether a write after *sequence* could change a row built from *session_ids*.

    :param sequence: A :func:`settled_sequence` sampled before the row was read.
    :param session_ids: The row's own session and every session it shows.
    :param family: Whether the row shows its session family.
    """
    with _lock:
        if _everything_sequence > sequence or (family and _family_sequence > sequence):
            return True
        return any(
            _session_sequences.get(normalize_uuid(sid) or sid, 0) > sequence for sid in session_ids
        )


def _publish(changes: _Changes) -> None:
    global _sequence, _everything_sequence, _family_sequence
    with _lock:
        _sequence += 1
        _recent.append((time.monotonic(), _sequence))
        if len(_session_sequences) >= _MAX_SESSIONS:
            _session_sequences.clear()
            _everything_sequence = _sequence
        if changes.everything:
            _everything_sequence = _sequence
        if changes.families:
            _family_sequence = _sequence
        for session_id in changes.sessions:
            _session_sequences[session_id] = _sequence


def _expanded(value: Any) -> Iterable[Any]:
    return value if isinstance(value, (list, tuple, set)) else (value,)


def _param_values(parameters: list[dict[str, Any]], name: str) -> list[Any]:
    """Every value bound to *name*, including multi-row inserts."""
    return [
        item
        for row in parameters
        for key, value in row.items()
        if key == name or key.startswith(f"{name}_m")
        for item in _expanded(value)
    ]


def _filtered_values(
    statement: Update | Delete, column: str, bind_names: Any, parameters: list[dict[str, Any]]
) -> list[Any] | None:
    """Return the values *statement* requires of *column*, or ``None`` if unbounded."""
    pending = [] if statement.whereclause is None else [statement.whereclause]
    while pending:
        clause = pending.pop()
        if isinstance(clause, BooleanClauseList):
            if clause.operator is operators.and_:
                pending.extend(clause.clauses)
            continue
        if not isinstance(clause, BinaryExpression):
            continue
        if clause.operator not in (operators.eq, operators.in_op):
            continue
        left, right = clause.left, clause.right
        if getattr(left, "name", None) != column or not isinstance(right, BindParameter):
            continue
        table = getattr(left, "table", None)
        if getattr(table, "name", None) != getattr(statement.table, "name", ""):
            continue
        name = bind_names.get(right)
        if name is None:
            return None
        values: list[Any] = []
        for row in parameters:
            if name in row:
                values.extend(_expanded(row[name]))
                continue
            # An expanding ``IN`` binds one numbered parameter per value.
            numbered = [v for k, v in row.items() if re.fullmatch(rf"{re.escape(name)}_\d+", k)]
            if not numbered:
                return None
            values.extend(numbered)
        return values
    return None


def _text_changes(statement: str) -> _Changes:
    """Describe a statement that is not a Core insert, update or delete."""
    body = _TEXT_NOISE.sub("", statement)
    keyword = _TEXT_KEYWORD.match(body)
    if keyword is not None and keyword.group().lower() in _TEXT_NON_WRITES:
        return _Changes()
    target = _TEXT_TARGET.match(body)
    if target is not None and target.group(1).lower() in _UNLISTED_TABLES:
        return _Changes()
    return _Changes(everything=True)


def _statement_changes(context: Any, statement: str) -> _Changes:
    """Describe what executing *statement* may change in session rows."""
    compiled = getattr(context, "compiled", None)
    construct = getattr(compiled, "statement", None)
    if getattr(construct, "is_select", False):
        return _Changes()
    if compiled is None or not isinstance(construct, (Insert, Update, Delete)):
        return _text_changes(statement)

    table = getattr(construct.table, "name", "")
    if table in _UNLISTED_TABLES:
        return _Changes()
    if table in _DELETE_ONLY_TABLES:
        return _Changes(everything=isinstance(construct, Delete))
    if table in _INSERT_IGNORED_TABLES and isinstance(construct, Insert):
        return _Changes()
    key = _SESSION_KEY_COLUMNS.get(table)
    if key is None:
        return _Changes(everything=True)

    parameters: list[dict[str, Any]] = context.compiled_parameters
    changes = _Changes()
    if isinstance(construct, Update):
        columns = {getattr(c, "key", c) for c in (construct._values or {})} or {
            name for row in parameters for name in row if name in construct.table.c
        }
        if columns and columns <= _LIVENESS_COLUMNS:
            return changes
        # A grant moved to another user changes who owns a member, so who represents.
        changes.families = table == "session_permissions" or bool(columns & _FAMILY_COLUMNS)
    else:
        changes.families = table in ("conversations", "session_permissions")

    if isinstance(construct, Insert):
        values = _param_values(parameters, key) or None
    else:
        values = _filtered_values(construct, key, compiled.bind_names, parameters)
    if values is None:
        changes.everything = True
        return changes
    # A new or moved child also changes its parent's row.
    for value in [*values, *_param_values(parameters, "parent_conversation_id")]:
        if isinstance(value, str):
            changes.sessions.add(normalize_uuid(value) or value)
        elif value is not None:
            changes.everything = True
    return changes


def _before_cursor_execute(
    conn: Connection,
    _cursor: Any,
    statement: str,
    _parameters: Any,
    context: Any,
    _executemany: bool,
) -> None:
    if context is not None and (
        context.isddl or context.execution_options.get(NO_ROW_CHANGE_OPTION)
    ):
        return
    try:
        changes = _statement_changes(context, statement)
    except Exception:  # noqa: BLE001 - an unreadable write must still invalidate
        changes = _Changes(everything=True)
    if not changes:
        return
    if conn.get_execution_options().get("isolation_level") == "AUTOCOMMIT":
        _publish(changes)
        return
    conn.info.setdefault(_PENDING_KEY, _Changes()).merge(changes)


def _commit(conn: Connection) -> None:
    changes = conn.info.pop(_PENDING_KEY, None)
    if changes is not None:
        _publish(changes)
        conn.info.setdefault(_REPUBLISH_KEY, _Changes()).merge(changes)


def _republish(info: dict[str, Any]) -> None:
    changes = info.pop(_REPUBLISH_KEY, None)
    if changes is not None:
        _publish(changes)


def _begin(conn: Connection) -> None:
    _republish(conn.info)
    conn.info.pop(_PENDING_KEY, None)


def _rollback(conn: Connection) -> None:
    # A lost connection has no info left, and asking for it would hide why it was lost.
    if not conn.invalidated:
        conn.info.pop(_PENDING_KEY, None)


def _checkin(_dbapi_connection: Any, record: Any) -> None:
    _republish(record.info)
    record.info.pop(_PENDING_KEY, None)


_installed = False


def install_change_tracking() -> None:
    """Listen on every engine of this process; safe to call more than once."""
    global _installed
    with _lock:
        if _installed:
            return
        _installed = True
    event.listen(Engine, "before_cursor_execute", _before_cursor_execute)
    event.listen(Engine, "commit", _commit)
    event.listen(Engine, "begin", _begin)
    event.listen(Engine, "rollback", _rollback)
    event.listen(Pool, "checkin", _checkin)
