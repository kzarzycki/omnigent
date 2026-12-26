"""Which writes make ``WS /v1/sessions/updates`` re-read which watched rows.

The server's own route builds the rows (captured from a real ``watch``); the hub
is then ticked with a fake clock, recording which ids it fetched.
"""

from __future__ import annotations

import contextlib
import dataclasses
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy import Engine, event, text

from omnigent.db.utils import get_or_create_engine
from omnigent.server import session_updates_hub
from omnigent.server.auth import LEVEL_OWNER, LEVEL_READ, RESERVED_USER_PUBLIC
from omnigent.server.routes import sessions as sessions_routes
from omnigent.server.routes._sessions.helpers import _set_read_state
from omnigent.stores.comment_store.sqlalchemy_store import SqlAlchemyCommentStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests.server import test_session_updates_perf as load
from tests.server.test_session_updates_perf import cold_caches  # noqa: F401 (autouse)

_USER = "user0@example.test"


class _Watch:
    """One user's watch set, ticked through a hub with a fake clock."""

    def __init__(self, call: dict[str, Any], ids: list[str]) -> None:
        self.ids = ids
        self.fetched: list[str] = []
        self.during_fetch: Callable[[], None] | None = None
        self.now = 1000.0
        self.hub = session_updates_hub.SessionUpdatesHub(clock=lambda: self.now)
        source = call["incremental"]

        async def _fetch(ids: list[str]) -> Any:
            self.fetched.extend(ids)
            result = await source.fetch(ids)
            if self.during_fetch is not None:
                mutate, self.during_fetch = self.during_fetch, None
                mutate()
            return result

        self.call = dict(call, fresh=False, incremental=dataclasses.replace(source, fetch=_fetch))

    async def tick(self) -> dict[str, Any]:
        """Advance one rescan interval; return each id's row (``None`` when removed)."""
        self.fetched.clear()
        self.now += 4.0
        rows = await self.hub.get_watched_rows(**dict(self.call, watched_ids=self.ids))
        return {cid: row.dump for cid, row in rows.items()}


@pytest_asyncio.fixture
async def watch(auth_app: FastAPI, db_uri: str, monkeypatch: pytest.MonkeyPatch) -> _Watch:
    monkeypatch.setattr(load, "_USERS", 1)
    monkeypatch.setattr(load, "_SESSIONS_PER_USER", 4)
    owned = load._seed(db_uri)
    [watcher] = load._capture_watchers(auth_app, owned, monkeypatch)
    result = _Watch(watcher.call, watcher.session_ids)
    await result.tick()
    return result


async def _assert_refetched(watch: _Watch, expected: list[str]) -> dict[str, Any]:
    rows = await watch.tick()
    assert Counter(watch.fetched) == Counter(expected)
    return rows


@pytest.mark.asyncio
async def test_unchanged_rows_are_not_read_again(watch: _Watch, db_uri: str) -> None:
    await _assert_refetched(watch, [])
    other = SqlAlchemyConversationStore(db_uri).create_conversation(title="unwatched")
    SqlAlchemyConversationStore(db_uri).update_conversation(other.id, title="still unwatched")
    await _assert_refetched(watch, [])


@pytest.mark.asyncio
async def test_each_write_path_refreshes_only_its_row(watch: _Watch, db_uri: str) -> None:
    conversations = SqlAlchemyConversationStore(db_uri)
    comments = SqlAlchemyCommentStore(db_uri)
    first, second, third, fourth = watch.ids

    conversations.update_conversation(first, title="renamed")
    assert (await _assert_refetched(watch, [first]))[first]["title"] == "renamed"

    conversations.set_labels(second, {"team": "other"})
    assert (await _assert_refetched(watch, [second]))[second]["labels"]["team"] == "other"

    comment = comments.add(third, "a.py", "note", 0, 1)
    assert (await _assert_refetched(watch, [third]))[third]["comments_count"] == 1
    comments.delete(comment.id, third)
    rows = await watch.tick()
    assert third in watch.fetched
    assert rows[third]["comments_count"] == 0

    conversations.update_conversation(fourth, archived=True)
    assert (await watch.tick())[fourth]["archived"] is True
    assert fourth in watch.fetched

    # Writes to two sessions between ticks re-read both and nothing else.
    conversations.set_labels(first, {"team": "a"})
    conversations.set_labels(second, {"team": "b"})
    await _assert_refetched(watch, [first, second])

    # A user's first read-state write re-reads everything; later ones name the row.
    _set_read_state(_USER, fourth, int(time.time()), True)
    await watch.tick()
    _set_read_state(_USER, third, int(time.time()), True)
    assert (await _assert_refetched(watch, [third]))[third]["viewer_unread"] is True

    sessions_routes._session_status_cache[fourth] = "running"
    try:
        assert (await _assert_refetched(watch, [fourth]))[fourth]["status"] == "running"
    finally:
        sessions_routes._session_status_cache.pop(fourth, None)


@pytest.mark.asyncio
async def test_child_session_changes_reach_the_parent_row(watch: _Watch, db_uri: str) -> None:
    conversations = SqlAlchemyConversationStore(db_uri)
    parent = watch.ids[0]
    child = conversations.create_conversation(parent_conversation_id=parent, kind="sub_agent")
    await _assert_refetched(watch, [parent])

    sessions_routes._session_status_cache[child.id] = "running"
    try:
        assert (await _assert_refetched(watch, [parent]))[parent]["status"] == "running"
    finally:
        sessions_routes._session_status_cache.pop(child.id, None)


@pytest.mark.asyncio
async def test_revoked_and_deleted_sessions_leave_the_stream(watch: _Watch, db_uri: str) -> None:
    conversations = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    first, second = watch.ids[:2]

    assert permissions.revoke(_USER, first)
    rows = await _assert_refetched(watch, [first])
    assert rows[first] is None

    permissions.grant(_USER, first, LEVEL_OWNER)
    assert (await _assert_refetched(watch, [first]))[first] is not None

    assert await conversations.delete_conversation(second)
    rows = await watch.tick()
    assert second in watch.fetched
    assert rows[second] is None


@pytest.mark.asyncio
async def test_a_revocation_by_another_process_drops_the_row_next_tick(
    watch: _Watch, db_uri: str
) -> None:
    """A write this process never sees must still not leave old access on the stream."""
    first = watch.ids[0]
    engine = get_or_create_engine(db_uri)
    placeholder = "?" if engine.dialect.name == "sqlite" else "%s"

    def _write_unseen(statement: str) -> None:
        # A DBAPI connection runs no SQLAlchemy events, so the tracker sees nothing.
        with contextlib.closing(engine.raw_connection()) as raw:
            cursor = raw.cursor()
            cursor.execute(
                f"{statement} WHERE conversation_id = {placeholder}", (bytes.fromhex(first),)
            )
            assert cursor.rowcount == 1
            raw.commit()

    _write_unseen(f"UPDATE session_permissions SET level = {LEVEL_READ}")
    assert (await _assert_refetched(watch, [first]))[first]["permission_level"] == LEVEL_READ

    _write_unseen("DELETE FROM session_permissions")
    rows = await _assert_refetched(watch, [first])
    assert rows[first] is None


@pytest.mark.asyncio
async def test_a_publicly_shared_row_is_not_re_read_until_the_share_ends(
    watch: _Watch, db_uri: str
) -> None:
    permissions = SqlAlchemyPermissionStore(db_uri)
    first = watch.ids[0]
    permissions.ensure_user(RESERVED_USER_PUBLIC)
    permissions.grant(RESERVED_USER_PUBLIC, first, LEVEL_READ)
    assert permissions.revoke(_USER, first)
    assert (await watch.tick())[first] is not None
    await _assert_refetched(watch, [])

    assert permissions.revoke(RESERVED_USER_PUBLIC, first)
    assert (await _assert_refetched(watch, [first]))[first] is None


@pytest.mark.asyncio
async def test_writes_that_name_no_session_refresh_every_row(watch: _Watch, db_uri: str) -> None:
    hosts = HostStore(db_uri)
    hosts.upsert_on_connect("0" * 32, "laptop", _USER)
    # A host heartbeat or status change reaches rows through liveness alone.
    await _assert_refetched(watch, [])

    SqlAlchemyPermissionStore(db_uri).ensure_user("another@example.test", is_admin=True)
    await _assert_refetched(watch, watch.ids)

    with get_or_create_engine(db_uri).begin() as connection:
        connection.execute(text("UPDATE conversations SET archived = archived"))
    await _assert_refetched(watch, watch.ids)

    hosts.delete_host("0" * 32)
    await _assert_refetched(watch, watch.ids)


@pytest.mark.asyncio
async def test_a_write_during_a_fetch_is_picked_up_next_tick(watch: _Watch, db_uri: str) -> None:
    conversations = SqlAlchemyConversationStore(db_uri)
    first = watch.ids[0]
    conversations.update_conversation(first, title="before the fetch")
    watch.during_fetch = lambda: conversations.update_conversation(first, title="during")

    assert (await watch.tick())[first]["title"] == "before the fetch"
    assert (await watch.tick())[first]["title"] == "during"
    await _assert_refetched(watch, [])


@pytest.mark.asyncio
async def test_a_rolled_back_write_changes_nothing(watch: _Watch, db_uri: str) -> None:
    with pytest.raises(RuntimeError), get_or_create_engine(db_uri).begin() as connection:
        connection.execute(text("UPDATE conversations SET archived = archived"))
        raise RuntimeError("roll back")
    await _assert_refetched(watch, [])


@pytest.mark.asyncio
async def test_old_rows_are_read_again(watch: _Watch) -> None:
    """The bound on what change tracking cannot see, such as another replica."""
    watch.now += session_updates_hub._MAX_ROW_AGE_S
    await _assert_refetched(watch, watch.ids)


@pytest.mark.asyncio
async def test_one_fetch_reads_labels_and_metadata_once(watch: _Watch) -> None:
    statements: list[str] = []

    def _record(_conn: object, _cursor: object, statement: str, *_args: object) -> None:
        statements.append(" ".join(statement.split()))

    fetcher: Callable[[list[str]], Awaitable[Any]] = watch.call["fetcher"]
    event.listen(Engine, "before_cursor_execute", _record)
    try:
        assert len(await fetcher(watch.ids)) == len(watch.ids)
    finally:
        event.remove(Engine, "before_cursor_execute", _record)

    for table in ("conversation_labels", "omnigent_conversation_metadata"):
        # On PostgreSQL one statement joins the two.
        reads = [s for s in statements if f"FROM {table}" in s or f"JOIN {table}" in s]
        assert len(reads) == 1, reads
