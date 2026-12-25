"""Managed SQLite sessions run with the connection settings without re-sending them."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from sqlalchemy import Engine, event, text

from omnigent.db.utils import get_or_create_engine, make_managed_session_maker


def _pragma_settings_and_statements(engine: Engine) -> tuple[tuple[int, int], list[str]]:
    """The settings one managed session runs with, and every statement it sent."""
    statements: list[str] = []

    def _record(_conn: Any, _cursor: Any, statement: str, *_a: Any) -> None:
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", _record)
    try:
        with make_managed_session_maker(engine)() as session:
            settings = (
                session.execute(text("PRAGMA foreign_keys")).scalar_one(),
                session.execute(text("PRAGMA busy_timeout")).scalar_one(),
            )
    finally:
        event.remove(engine, "before_cursor_execute", _record)
    return settings, statements


def test_managed_sessions_apply_the_pragmas_once_per_connection(tmp_path: Path) -> None:
    """Every session runs with both settings, but only a connection's first one sets them.

    The engine has just migrated its database, which leaves foreign keys off on the
    connection it used, so the first session can't rely on the connect hook.
    """
    engine = get_or_create_engine(f"sqlite:///{tmp_path / 'pragmas.db'}")
    pooled = engine.pool.checkedin()  # type: ignore[attr-defined]
    sessions = [_pragma_settings_and_statements(engine) for _ in range(3 * pooled)]
    assert {settings for settings, _ in sessions} == {(1, 20000)}
    applied = [statements.count("PRAGMA foreign_keys = ON") for _, statements in sessions]
    assert sum(applied) == pooled
    assert sessions[-1][1] == ["PRAGMA foreign_keys", "PRAGMA busy_timeout"]
    # A new connection starts over.
    engine.dispose()
    settings, statements = _pragma_settings_and_statements(engine)
    assert settings == (1, 20000)
    assert statements[:2] == ["PRAGMA foreign_keys = ON", "PRAGMA busy_timeout = 20000"]
