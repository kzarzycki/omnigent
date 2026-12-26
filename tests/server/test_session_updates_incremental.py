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
from types import SimpleNamespace
from typing import Any

import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy import Engine, event, text

from omnigent.db.utils import get_or_create_engine
from omnigent.server import session_updates_hub
from omnigent.server.auth import LEVEL_OWNER, LEVEL_READ, RESERVED_USER_PUBLIC
from omnigent.server.host_registry import HostRegistry
from omnigent.server.routes import sessions as sessions_routes
from omnigent.server.routes._sessions.helpers import _set_read_state
from omnigent.server.routes._sessions.orchestration import _mark_dispatch_in_flight
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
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


def _write_unseen(db_uri: str, statement: str, *values: object) -> None:
    """Write as another server process would: no SQLAlchemy event, so nothing is tracked."""
    engine = get_or_create_engine(db_uri)
    placeholder = "?" if engine.dialect.name == "sqlite" else "%s"
    with contextlib.closing(engine.raw_connection()) as raw:
        cursor = raw.cursor()
        cursor.execute(statement.replace("?", placeholder), values)
        assert cursor.rowcount == 1
        raw.commit()


@pytest.mark.asyncio
async def test_runner_liveness_alone_refreshes_its_row(watch: _Watch, db_uri: str) -> None:
    conversations = SqlAlchemyConversationStore(db_uri)
    first = watch.ids[0]
    runner = "runner-liveness-test"
    assert conversations.set_runner_id(first, runner)
    assert (await _assert_refetched(watch, [first]))[first]["runner_online"] is False

    # Stamping and clearing write only liveness, which change tracking skips.
    conversations.touch_runner_liveness([runner], int(time.time()), force=True)
    assert (await _assert_refetched(watch, [first]))[first]["runner_online"] is True

    conversations.clear_runner_liveness(runner)
    assert (await _assert_refetched(watch, [first]))[first]["runner_online"] is False


@pytest.mark.asyncio
async def test_host_liveness_alone_refreshes_its_row(
    watch: _Watch, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = "1" * 32
    first = watch.ids[0]
    # The test app has no host store, so host liveness is the tunnel registry's.
    tunnels: set[str] = set()
    monkeypatch.setattr(
        HostRegistry,
        "get",
        lambda _self, host_id: (
            SimpleNamespace(hello=SimpleNamespace(version="1")) if host_id in tunnels else None
        ),
    )
    HostStore(db_uri).upsert_on_connect(host, "laptop", _USER)
    SqlAlchemyConversationStore(db_uri).set_host_id(first, host, workspace="/tmp/work")
    assert (await _assert_refetched(watch, [first]))[first]["host_online"] is False

    tunnels.add(host)
    assert (await _assert_refetched(watch, [first]))[first]["host_online"] is True

    tunnels.clear()
    assert (await _assert_refetched(watch, [first]))[first]["host_online"] is False


@pytest.mark.asyncio
async def test_a_message_waiting_on_its_runner_refreshes_its_row(watch: _Watch) -> None:
    first = watch.ids[0]
    with _mark_dispatch_in_flight(first):
        assert (await _assert_refetched(watch, [first]))[first]["status"] == "running"
    assert (await _assert_refetched(watch, [first]))[first]["status"] == "idle"


@pytest.mark.asyncio
async def test_losing_admin_drops_a_row_seen_only_as_admin(watch: _Watch, db_uri: str) -> None:
    permissions = SqlAlchemyPermissionStore(db_uri)
    first = watch.ids[0]
    permissions.set_admin(_USER, True)
    assert permissions.revoke(_USER, first)
    assert (await watch.tick())[first] is not None
    await _assert_refetched(watch, [])

    _write_unseen(db_uri, "UPDATE users SET is_admin = FALSE WHERE id = ?", _USER)
    assert (await _assert_refetched(watch, [first]))[first] is None


@pytest.mark.asyncio
async def test_family_members_and_representative_reach_the_watched_row(
    watch: _Watch, db_uri: str
) -> None:
    conversations = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    first = watch.ids[0]
    representative = conversations.create_conversation(title="representative")
    member = conversations.create_conversation(title="member")
    for sibling in (representative, member):
        permissions.grant(_USER, sibling.id, LEVEL_OWNER)
    conversations.add_new_sibling(representative.id, first, user_id=_USER, move_existing=True)
    conversations.add_new_sibling(representative.id, member.id, user_id=_USER, move_existing=True)
    rows = await watch.tick()
    assert rows[first]["family"]["representative_id"] == representative.id

    # A member the row does not name: only the family flag can catch this.
    conversations.update_conversation(member.id, title="renamed")
    await _assert_refetched(watch, [first])

    # Live state writes nothing: only the representative's id in the row's deps can.
    sessions_routes._session_status_cache[representative.id] = "running"
    try:
        await _assert_refetched(watch, [first])
    finally:
        sessions_routes._session_status_cache.pop(representative.id, None)


@pytest.mark.asyncio
async def test_reassigned_grants_reach_family_siblings(watch: _Watch, db_uri: str) -> None:
    conversations = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    first = watch.ids[0]
    previous = "previous@example.test"
    representative = conversations.create_conversation(title="representative")
    permissions.ensure_user(previous)
    permissions.grant(previous, representative.id, LEVEL_OWNER)
    conversations.add_new_sibling(representative.id, first, user_id=_USER, move_existing=True)
    assert (await watch.tick())[first]["family"]["representative_id"] == first

    # The update names only the representative, which the watched row does not show yet.
    assert permissions.reassign_user_grants(previous, _USER) == 1
    rows = await _assert_refetched(watch, [first])
    assert rows[first]["family"]["representative_id"] == representative.id


@pytest.mark.asyncio
async def test_agent_edits_refresh_every_row(watch: _Watch, db_uri: str) -> None:
    agents = SqlAlchemyAgentStore(db_uri)
    # A new agent is bound to no session yet.
    agents.create(agent_id="2" * 32, name="unused", bundle_location="unused/bundle")
    await _assert_refetched(watch, [])

    assert agents.update(load._AGENT_ID, f"{load._AGENT_ID}/edited") is not None
    await _assert_refetched(watch, watch.ids)

    assert agents.delete("2" * 32)
    await _assert_refetched(watch, watch.ids)
