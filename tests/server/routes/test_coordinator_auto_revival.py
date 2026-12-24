"""Post-restart coordinator auto-revival when a host reconnects."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from typing import Any
from unittest.mock import MagicMock

import pytest

from omnigent.entities import Conversation
from omnigent.runtime import set_runner_router
from omnigent.server import session_revival
from omnigent.server.routes._sessions import common as _sessions_common
from omnigent.server.routes._sessions.orchestration import (
    _note_runner_idle_shutdown,
    _revive_subagent_parent,
)
from omnigent.stores.conversation_store import (
    CREATED_BY_SESSION_LABEL_KEY,
    INTENTIONALLY_STOPPED_LABEL_KEY,
    PINNED_LABEL_KEY,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.tools.builtins.session_keep import KEEP_LABEL_KEY
from omnigent.util.session_lifecycle import CLOSED_LABEL_KEY, CLOSED_LABEL_VALUE

_HOST_ID = "0" * 31 + "a"


@pytest.fixture
def store(db_uri: str) -> SqlAlchemyConversationStore:
    return SqlAlchemyConversationStore(db_uri)


@pytest.fixture
def online_runners() -> Iterator[set[str]]:
    online: set[str] = set()
    router = MagicMock()
    router.runner_is_online.side_effect = lambda runner_id: runner_id in online
    set_runner_router(router)
    yield online
    set_runner_router(None)


@pytest.fixture
def relaunched(
    store: SqlAlchemyConversationStore, monkeypatch: pytest.MonkeyPatch
) -> Iterator[list[str]]:
    from omnigent.server.routes.sessions import routes_events

    calls: list[str] = []

    async def _retry(*, session_id: str, **_: Any) -> None:
        calls.append(session_id)

    monkeypatch.setattr(routes_events, "_retry_session_single_flight", _retry)
    session_revival.configure(object(), store)
    yield calls
    session_revival.configure(None, None)


def _create_hosted_session(
    store: SqlAlchemyConversationStore,
    *,
    runner_id: str | None = "runner-dead",
    host_id: str | None = _HOST_ID,
    labels: dict[str, str] | None = None,
    archived: bool = False,
    parent_conversation_id: str | None = None,
    kind: str = "default",
) -> str:
    conv = store.create_conversation(
        kind=kind,
        parent_conversation_id=parent_conversation_id,
        host_id=host_id,
        workspace="/workspace/example",
        runner_id=runner_id,
    )
    if labels:
        store.set_labels(conv.id, labels)
    if archived:
        store.update_conversation(conv.id, archived=True)
    return conv.id


async def _drain_revivals() -> None:
    if session_revival._tasks:
        await asyncio.gather(*list(session_revival._tasks.values()), return_exceptions=True)


def test_coordinator_revive_delay_env_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OMNIGENT_COORDINATOR_REVIVE_DELAY_S", raising=False)
    assert session_revival._coordinator_revive_delay_s() == 2.0

    monkeypatch.setenv("OMNIGENT_COORDINATOR_REVIVE_DELAY_S", "4.5")
    assert session_revival._coordinator_revive_delay_s() == 4.5

    monkeypatch.setenv("OMNIGENT_COORDINATOR_REVIVE_DELAY_S", "-3")
    assert session_revival._coordinator_revive_delay_s() == 0.0

    monkeypatch.setenv("OMNIGENT_COORDINATOR_REVIVE_DELAY_S", "not-a-number")
    assert session_revival._coordinator_revive_delay_s() == 2.0


@pytest.mark.asyncio
async def test_revives_pinned_keep_alive_active_children_and_subscriptions(
    store: SqlAlchemyConversationStore,
    online_runners: set[str],
    relaunched: list[str],
) -> None:
    del online_runners
    pinned = _create_hosted_session(
        store, runner_id="runner-pinned", labels={PINNED_LABEL_KEY: "1700000000"}
    )
    user_pinned = _create_hosted_session(
        store, runner_id="runner-user-pinned", labels={f"{PINNED_LABEL_KEY}.user-1": "1"}
    )
    family_pinned = _create_hosted_session(store, runner_id="runner-family-pinned")
    family_member = _create_hosted_session(store, runner_id=None)
    store.set_session_nest(family_member, family_pinned, user_id="user-1")
    store.set_family_pin(family_pinned, "1700000001", user_id="user-1")
    keep_default = _create_hosted_session(
        store, runner_id="runner-keep", labels={KEEP_LABEL_KEY: "TRUE"}
    )
    keep_omni = _create_hosted_session(
        store, runner_id="runner-keep-omni", labels={"omni.keep_alive": "1"}
    )
    keep_omnigent = _create_hosted_session(
        store, runner_id="runner-keep-omnigent", labels={"omnigent.keep_alive": "Yes"}
    )

    parent_direct = _create_hosted_session(store, runner_id="runner-parent-direct")
    direct_child = _create_hosted_session(
        store,
        kind="sub_agent",
        parent_conversation_id=parent_direct,
        runner_id="runner-direct-child",
    )
    store.set_session_live_status(direct_child, "running")

    parent_created = _create_hosted_session(store, runner_id="runner-parent-created")
    created_child = _create_hosted_session(
        store,
        runner_id="runner-created-child",
        labels={CREATED_BY_SESSION_LABEL_KEY: parent_created},
    )
    store.set_session_live_status(created_child, "waiting")

    subscriber = _create_hosted_session(store, runner_id="runner-subscriber")
    watched_target = _create_hosted_session(store, runner_id="runner-target")
    store.add_session_subscription(subscriber, watched_target)

    revived = await session_revival.revive_host_coordinators(_HOST_ID, delay_s=0.0)
    await _drain_revivals()

    expected = {
        pinned,
        user_pinned,
        family_pinned,
        keep_default,
        keep_omni,
        keep_omnigent,
        parent_direct,
        parent_created,
        subscriber,
    }
    assert set(revived) == expected
    assert set(relaunched) == expected


@pytest.mark.asyncio
async def test_skips_online_archived_closed_stopped_and_plain_idle_sessions(
    store: SqlAlchemyConversationStore,
    online_runners: set[str],
    relaunched: list[str],
) -> None:
    already_online = _create_hosted_session(
        store, runner_id="runner-online", labels={PINNED_LABEL_KEY: "1"}
    )
    online_runners.add("runner-online")

    archived = _create_hosted_session(
        store, runner_id="runner-archived", labels={PINNED_LABEL_KEY: "1"}, archived=True
    )
    closed = _create_hosted_session(
        store,
        runner_id="runner-closed",
        labels={PINNED_LABEL_KEY: "1", CLOSED_LABEL_KEY: CLOSED_LABEL_VALUE},
    )
    stopped = _create_hosted_session(
        store, runner_id="runner-stopped", labels={PINNED_LABEL_KEY: "1"}
    )
    plain_idle = _create_hosted_session(store, runner_id="runner-idle")
    falsy_keep = _create_hosted_session(
        store,
        runner_id="runner-falsy-keep",
        labels={KEEP_LABEL_KEY: "false", "omni.keep_alive": "0", "omnigent.keep_alive": "no"},
    )
    no_runner = _create_hosted_session(store, runner_id=None, labels={PINNED_LABEL_KEY: "1"})

    _sessions_common._intentional_stop_sessions[stopped] = "runner-stopped"
    try:
        revived = await session_revival.revive_host_coordinators(_HOST_ID, delay_s=0.0)
        await _drain_revivals()
    finally:
        _sessions_common._intentional_stop_sessions.pop(stopped, None)

    assert revived == []
    assert relaunched == []
    assert {already_online, archived, closed, stopped, plain_idle, falsy_keep, no_runner}


@pytest.mark.asyncio
async def test_schedule_is_single_flight_and_honors_settle_delay(
    store: SqlAlchemyConversationStore,
    online_runners: set[str],
    relaunched: list[str],
) -> None:
    reconnecting = _create_hosted_session(
        store, runner_id="runner-reconnecting", labels={PINNED_LABEL_KEY: "1"}
    )
    still_offline = _create_hosted_session(
        store, runner_id="runner-offline", labels={"omnigent.keep_alive": "true"}
    )

    task_a = session_revival.schedule_host_coordinator_revival(_HOST_ID, delay_s=0.05)
    task_b = session_revival.schedule_host_coordinator_revival(_HOST_ID, delay_s=0.05)
    assert task_a is not None
    assert task_a is task_b

    # Runner reconnects during the settle window -> must not be relaunched.
    online_runners.add("runner-reconnecting")
    await task_a
    await _drain_revivals()

    assert relaunched == [still_offline]
    assert reconnecting not in relaunched


@pytest.mark.asyncio
async def test_configure_cancels_pending_host_revival_tasks(
    store: SqlAlchemyConversationStore,
    online_runners: set[str],
    relaunched: list[str],
) -> None:
    del online_runners
    _create_hosted_session(store, runner_id="runner-waiting", labels={PINNED_LABEL_KEY: "1"})
    task = session_revival.schedule_host_coordinator_revival(_HOST_ID, delay_s=30.0)
    assert task is not None
    assert not task.done()

    session_revival.configure(None, None)
    with pytest.raises(asyncio.CancelledError):
        await task
    assert relaunched == []


@pytest.mark.asyncio
async def test_revives_pinned_coordinator_past_500_archived_host_rows(
    store: SqlAlchemyConversationStore,
    online_runners: set[str],
    relaunched: list[str],
) -> None:
    del online_runners
    ids = [
        _create_hosted_session(store, runner_id=f"runner-{i}", archived=True) for i in range(520)
    ]
    last = max(ids)
    store.update_conversation(last, archived=False)
    store.set_labels(last, {PINNED_LABEL_KEY: "1700000000"})

    revived = await session_revival.revive_host_coordinators(_HOST_ID, delay_s=0.0)
    await _drain_revivals()

    assert revived == [last]
    assert relaunched == [last]


@pytest.mark.asyncio
async def test_stopped_pinned_coordinator_stays_stopped_after_restart_until_resumed(
    store: SqlAlchemyConversationStore,
    online_runners: set[str],
    relaunched: list[str],
) -> None:
    del online_runners
    sid = _create_hosted_session(
        store, runner_id="runner-stopped", labels={PINNED_LABEL_KEY: "1700000000"}
    )
    session_revival.mark_session_intentionally_stopped(sid, "runner-stopped", store)
    persisted = store.get_conversation(sid)
    assert persisted is not None
    assert persisted.labels.get(INTENTIONALLY_STOPPED_LABEL_KEY) == "true"

    # Simulate a server restart: in-memory state is wiped, only the DB row remains.
    _sessions_common._intentional_stop_sessions.clear()
    session_revival.configure(object(), store)

    revived = await session_revival.revive_host_coordinators(_HOST_ID, delay_s=0.0)
    await _drain_revivals()
    assert revived == []
    assert relaunched == []

    # check_launch also vetoes an automatic relaunch while durably stopped.
    token = session_revival._reviving.set(sid)
    try:
        with pytest.raises(session_revival.RevivalWithdrawn):
            await session_revival.check_launch(sid, ("runner-stopped", "runner-new"), store)
    finally:
        session_revival._reviving.reset(token)

    # User resumes/messages the session -> clears durable stop -> eligible again.
    session_revival.clear_session_intentionally_stopped(sid, store)
    revived_after_resume = await session_revival.revive_host_coordinators(_HOST_ID, delay_s=0.0)
    await _drain_revivals()
    assert revived_after_resume == [sid]
    assert relaunched == [sid]


@pytest.mark.asyncio
async def test_stop_session_route_persists_stop_marker_and_retry_clears_it(
    app: Any,
    client: Any,
    db_uri: str,
    online_runners: set[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock

    from omnigent.server.routes import sessions as _sessions_facade
    from omnigent.server.routes.sessions import routes_events

    del online_runners
    store = SqlAlchemyConversationStore(db_uri)
    sid = _create_hosted_session(
        store, runner_id="runner-route-stop", labels={PINNED_LABEL_KEY: "1700000000"}
    )
    monkeypatch.setattr(
        _sessions_facade, "_stop_session_host_runner", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(
        routes_events,
        "_retry_session_single_flight",
        lambda **_kwargs: asyncio.sleep(0, result={"queued": False, "recovered": True}),
    )

    stop_resp = await client.post(
        f"/v1/sessions/{sid}/events",
        json={"type": "stop_session", "data": {}},
    )
    assert stop_resp.status_code == 202
    stopped_row = store.get_conversation(sid)
    assert stopped_row is not None
    assert stopped_row.labels.get(INTENTIONALLY_STOPPED_LABEL_KEY) == "true"

    # Simulate restart: clear in-memory stop map, sweep skips it.
    _sessions_common._intentional_stop_sessions.clear()
    session_revival.configure(app, store)
    try:
        assert await session_revival.revive_host_coordinators(_HOST_ID, delay_s=0.0) == []
    finally:
        session_revival.configure(None, None)

    retry_resp = await client.post(
        f"/v1/sessions/{sid}/events",
        json={"type": "retry_session", "data": {}},
    )
    assert retry_resp.status_code == 202
    resumed_row = store.get_conversation(sid)
    assert resumed_row is not None
    assert INTENTIONALLY_STOPPED_LABEL_KEY not in resumed_row.labels


@pytest.mark.asyncio
async def test_stop_session_route_marker_cleared_by_user_message_event(
    app: Any,
    client: Any,
    db_uri: str,
    online_runners: set[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock

    from omnigent.server.routes import sessions as _sessions_facade

    del online_runners
    store = SqlAlchemyConversationStore(db_uri)
    sid = _create_hosted_session(
        store, runner_id="runner-route-msg", labels={PINNED_LABEL_KEY: "1700000000"}
    )
    monkeypatch.setattr(
        _sessions_facade, "_stop_session_host_runner", AsyncMock(return_value=True)
    )

    stop_resp = await client.post(
        f"/v1/sessions/{sid}/events",
        json={"type": "stop_session", "data": {}},
    )
    assert stop_resp.status_code == 202
    stopped_row = store.get_conversation(sid)
    assert stopped_row is not None
    assert stopped_row.labels.get(INTENTIONALLY_STOPPED_LABEL_KEY) == "true"

    # Simulate restart: wipe in-memory stop map; durable label still keeps it stopped.
    _sessions_common._intentional_stop_sessions.clear()
    assert session_revival.is_session_intentionally_stopped(
        sid, "runner-route-msg", labels=stopped_row.labels
    )

    # Posting a user message clears the durable stop marker (even if no live runner is bound).
    await client.post(
        f"/v1/sessions/{sid}/events",
        json={
            "type": "message",
            "data": {
                "role": "user",
                "content": [{"type": "input_text", "text": "resume session"}],
            },
        },
    )
    resumed_row = store.get_conversation(sid)
    assert resumed_row is not None
    assert INTENTIONALLY_STOPPED_LABEL_KEY not in resumed_row.labels
    assert not session_revival.is_session_intentionally_stopped(
        sid, "runner-route-msg", labels=resumed_row.labels
    )
    session_revival.configure(app, store)
    try:
        assert session_revival.is_auto_revive_coordinator(resumed_row, store) == "pinned"
    finally:
        session_revival.configure(None, None)


@pytest.mark.asyncio
async def test_host_connect_callback_schedules_coordinator_revival(
    db_uri: str,
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.runtime.agent_cache import AgentCache
    from omnigent.server import app as app_module
    from omnigent.server.routes import host_tunnel as host_tunnel_module
    from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
    from omnigent.stores.artifact_store.local import LocalArtifactStore
    from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
    from omnigent.stores.host_store import HostStore

    captured: dict[str, Any] = {}
    real_create_router = host_tunnel_module.create_host_tunnel_router

    def _spy_create_host_tunnel_router(*args: Any, **kwargs: Any) -> Any:
        captured["on_host_connect"] = kwargs.get("on_host_connect")
        return real_create_router(*args, **kwargs)

    scheduled_hosts: list[str] = []
    monkeypatch.setattr(
        host_tunnel_module, "create_host_tunnel_router", _spy_create_host_tunnel_router
    )
    monkeypatch.setattr(
        session_revival,
        "schedule_host_coordinator_revival",
        lambda host_id, **_kw: scheduled_hosts.append(host_id),
    )

    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    app_module.create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        host_store=HostStore(db_uri),
    )
    on_host_connect = captured.get("on_host_connect")
    assert callable(on_host_connect)
    await on_host_connect(_HOST_ID, "owner-1")
    assert scheduled_hosts == [_HOST_ID]


@pytest.mark.asyncio
async def test_settle_delay_waits_before_scanning_host_coordinators(
    store: SqlAlchemyConversationStore,
    online_runners: set[str],
    relaunched: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time

    reconnecting = _create_hosted_session(
        store, runner_id="runner-delayed", labels={PINNED_LABEL_KEY: "1"}
    )
    list_calls = 0
    real_list = store.list_host_conversation_ids

    def _spy_list(*args: Any, **kwargs: Any) -> list[str]:
        nonlocal list_calls
        list_calls += 1
        return real_list(*args, **kwargs)

    monkeypatch.setattr(store, "list_host_conversation_ids", _spy_list)

    started = time.monotonic()
    task = session_revival.schedule_host_coordinator_revival(_HOST_ID, delay_s=0.12)
    assert task is not None

    # Halfway through the settle window the sweep must still be sleeping, not scanning.
    await asyncio.sleep(0.03)
    assert not task.done()
    assert list_calls == 0
    assert relaunched == []

    # Runner reconnects while the settle sleep is still active -> must be skipped.
    online_runners.add("runner-delayed")
    await task
    elapsed = time.monotonic() - started
    await _drain_revivals()

    assert elapsed >= 0.10
    assert list_calls >= 1
    assert relaunched == []
    assert reconnecting not in relaunched


@pytest.mark.asyncio
async def test_an_idle_exit_is_not_revived_by_the_host_sweep_after_a_restart(
    store: SqlAlchemyConversationStore,
    online_runners: set[str],
    relaunched: list[str],
) -> None:
    del online_runners
    pinned = _create_hosted_session(
        store, runner_id="runner-idle-exit", labels={PINNED_LABEL_KEY: "1700000000"}
    )
    await session_revival.record_idle_exit("runner-idle-exit")
    # A restart forgets everything the server held in memory.
    session_revival.configure(object(), store)

    assert await session_revival.revive_host_coordinators(_HOST_ID, delay_s=0.0) == []

    # The mark is the exited runner's only: its successor dying is a crash again.
    store.replace_runner_id(pinned, "runner-next")
    assert await session_revival.revive_host_coordinators(_HOST_ID, delay_s=0.0) == [pinned]
    await _drain_revivals()
    assert relaunched == [pinned]


@pytest.mark.asyncio
async def test_a_sub_agent_result_wakes_an_idle_exited_parent_without_counting(
    store: SqlAlchemyConversationStore,
    online_runners: set[str],
    relaunched: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    del online_runners
    from omnigent.server.routes.sessions import routes_events

    async def _launch(*, session_id: str, conversation: Conversation, **_: Any) -> None:
        # The host launch's own last check, which refuses a stopped session.
        await session_revival.check_launch(session_id, (conversation.runner_id,), store)
        relaunched.append(session_id)

    monkeypatch.setattr(routes_events, "_retry_session_single_flight", _launch)
    parent = _create_hosted_session(store, runner_id="runner-exit-0")
    child_id = _create_hosted_session(
        store, kind="sub_agent", parent_conversation_id=parent, runner_id="runner-child"
    )
    child = store.get_conversation(child_id)
    assert child is not None

    # Twice the hourly budget of crash relaunches.
    exits = session_revival.MAX_REVIVES_PER_HOUR * 2
    for number in range(exits):
        runner_id = f"runner-exit-{number}"
        store.replace_runner_id(parent, runner_id)
        await session_revival.record_idle_exit(runner_id)
        _note_runner_idle_shutdown(runner_id, [store.get_conversation(parent)])
        assert await _revive_subagent_parent(child, None, store)
        await _drain_revivals()

    assert relaunched == [parent] * exits

    # A Stop after the exit still keeps the parent down.
    store.set_labels(parent, {INTENTIONALLY_STOPPED_LABEL_KEY: "true"})
    stopped = store.get_conversation(parent)
    assert stopped is not None
    assert not session_revival.revive(stopped, why="test")
