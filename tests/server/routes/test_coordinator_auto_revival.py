"""Post-restart coordinator auto-revival when a host reconnects."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from typing import Any
from unittest.mock import MagicMock

import pytest

from omnigent.runtime import set_runner_router
from omnigent.server import session_revival
from omnigent.server.routes._sessions import common as _sessions_common
from omnigent.stores.conversation_store import (
    CREATED_BY_SESSION_LABEL_KEY,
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
