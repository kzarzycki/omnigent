"""Load of the ``WS /v1/sessions/updates`` hub: many watchers, one changing session.

Sixty users each watch their own sessions; every tick one session changes. The
rows are built by the server's own route (captured from a real ``watch``) and
ticked through the hub with a fake clock four seconds apart. Hot caches are set
to expire at once, as they would have between real ticks.

The in-process baseline re-reads every watched row on every tick, which is what the
hub does without change tracking. Run with ``-s`` to see the measured numbers.
"""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine, event

from omnigent.db.db_models import current_workspace_id
from omnigent.server import session_updates_hub
from omnigent.server.auth import LEVEL_OWNER
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

_USERS = 60
_SESSIONS_PER_USER = 10
_TICKS = 6
# SQL statements these ticks cost on unmodified ``mine``, run with this same test.
_MINE_STATEMENTS = 3960
_AGENT_ID = "087b7cb7ac30abf4debfaa578d052ec6"


@pytest.fixture(autouse=True)
def cold_caches(monkeypatch: pytest.MonkeyPatch) -> None:
    """Expire every hot read cache before the next tick (stores read this when built)."""
    monkeypatch.setenv("OMNIGENT_HOT_READ_CACHE_TTL_S", "0.000001")


@dataclass
class _Watcher:
    user_id: str
    session_ids: list[str]
    call: dict[str, Any]


@dataclass
class Load:
    """What one measured run of ticks cost."""

    statements: int = 0
    cpu_s: float = 0.0
    wall_s: float = 0.0


@contextmanager
def measure(load: Load) -> Iterator[None]:
    def _count(*_args: object) -> None:
        load.statements += 1

    event.listen(Engine, "before_cursor_execute", _count)
    cpu, wall = time.process_time(), time.perf_counter()
    try:
        yield
    finally:
        load.cpu_s += time.process_time() - cpu
        load.wall_s += time.perf_counter() - wall
        event.remove(Engine, "before_cursor_execute", _count)


def _seed(db_uri: str) -> dict[str, list[str]]:
    agents = SqlAlchemyAgentStore(db_uri)
    conversations = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    agents.create(agent_id=_AGENT_ID, name="bench-agent", bundle_location=f"{_AGENT_ID}/bundle")
    owned: dict[str, list[str]] = {}
    for index in range(_USERS):
        user_id = f"user{index}@example.test"
        permissions.ensure_user(user_id)
        owned[user_id] = []
        for number in range(_SESSIONS_PER_USER):
            conv = conversations.create_conversation(
                title=f"session {index}.{number}", agent_id=_AGENT_ID
            )
            conversations.set_labels(conv.id, {"omni_project": "bench", "team": "core"})
            permissions.grant(user_id, conv.id, LEVEL_OWNER)
            owned[user_id].append(conv.id)
    return owned


def _capture_watchers(
    app: FastAPI, owned: dict[str, list[str]], monkeypatch: pytest.MonkeyPatch
) -> list[_Watcher]:
    """Send one real ``watch`` per user and keep what the route passed to the hub."""
    calls: list[dict[str, Any]] = []
    original = session_updates_hub.SessionUpdatesHub.get_watched_rows

    async def _spy(self: Any, **kwargs: Any) -> Any:
        calls.append(kwargs)
        return await original(self, **kwargs)

    monkeypatch.setattr(session_updates_hub.SessionUpdatesHub, "get_watched_rows", _spy)
    watchers: list[_Watcher] = []
    client = TestClient(app)
    for user_id, session_ids in owned.items():
        headers = {"X-Forwarded-Email": user_id}
        with client.websocket_connect("/v1/sessions/updates", headers=headers) as ws:
            ws.send_text(json.dumps({"type": "watch", "session_ids": session_ids}))
            assert len(json.loads(ws.receive_text())["items"]) == len(session_ids)
        watchers.append(_Watcher(user_id, session_ids, calls[-1]))
    monkeypatch.setattr(session_updates_hub.SessionUpdatesHub, "get_watched_rows", original)
    return watchers


async def _run_ticks(
    watchers: list[_Watcher], db_uri: str, *, incremental: bool, label: str
) -> Load:
    """Tick every watcher, changing one session before each tick; check it arrives."""
    conversations = SqlAlchemyConversationStore(db_uri)
    now = [1000.0]
    hub = session_updates_hub.SessionUpdatesHub(clock=lambda: now[0])

    async def _tick() -> dict[str, Any]:
        seen: dict[str, Any] = {}
        for watcher in watchers:
            call = dict(watcher.call, fresh=False)
            if not incremental:
                call.pop("incremental", None)
            call["watched_ids"] = watcher.session_ids
            rows = await hub.get_watched_rows(**call)
            seen.update({cid: row.dump for cid, row in rows.items()})
        return seen

    await _tick()
    load = Load()
    for tick in range(_TICKS):
        watcher = watchers[tick % len(watchers)]
        changed = watcher.session_ids[tick % len(watcher.session_ids)]
        title = f"{label} {tick}"
        conversations.update_conversation(changed, title=title)
        now[0] += 4.0
        with measure(load):
            seen = await _tick()
        assert seen[changed]["title"] == title
    return load


@pytest.mark.asyncio
async def test_one_changing_session_costs_far_less_than_a_full_rescan(
    auth_app: FastAPI, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    owned = _seed(db_uri)
    watchers = _capture_watchers(auth_app, owned, monkeypatch)
    assert watchers[0].call["workspace_id"] == current_workspace_id()

    full = await _run_ticks(watchers, db_uri, incremental=False, label="full")
    changed_only = await _run_ticks(watchers, db_uri, incremental=True, label="changed")

    print(
        f"\n{_USERS} watchers x {_SESSIONS_PER_USER} sessions, {_TICKS} ticks\n"
        f"full rescan:  {full}\nchanged only: {changed_only}"
    )
    assert changed_only.statements * 3 <= _MINE_STATEMENTS
    # The in-process rescan is already leaner than mine's (one read per table), so
    # CPU and wall fall short of 3x against it: about 2.5x on PostgreSQL and 3x on
    # SQLite. The floor leaves room for machine noise.
    assert changed_only.cpu_s * 2 <= full.cpu_s
    assert changed_only.wall_s * 2 <= full.wall_s
