"""Which runner a session is put on, and who may end one that several sessions use."""

from __future__ import annotations

import asyncio
import dataclasses
from types import SimpleNamespace
from typing import Any

import pytest

from omnigent.entities import Conversation
from omnigent.host.frames import HostHelloFrame
from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
from omnigent.server import session_live_state, shared_runners
from omnigent.server.routes._sessions.helpers import _owns_host_runner
from omnigent.server.shared_runners import (
    SHARED_RUNNER_LABEL_KEY,
    Placement,
    SharedRunners,
    claim_end,
    give_up,
    kept_by_others,
    still_starting,
)
from omnigent.stores.conversation_store import INTENTIONALLY_STOPPED_LABEL_KEY
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

_HOST = "a" * 32
_OPEN = OSEnvSpec(type="caller_process", sandbox=OSEnvSandboxSpec(type="none"))


class _Hosts:
    """The part of ``HostRegistry`` a placement reads."""

    autocompact_tokens = None
    thinking: bool | None = None

    def __init__(self) -> None:
        self.online: set[str] = set()
        self.attached: list[str] = []

        async def attach(conv: Conversation) -> None:
            self.attached.append(conv.id)

        self.shared_runners = SharedRunners(self.online.__contains__, attach)

    def thinking_summaries(self, _conv: Conversation) -> bool | None:
        return self.thinking

    def mcp_disabled_servers_active_harnesses(self) -> None:
        return None


def _connection(*, agents: list[str] | None = None, **fields: Any) -> Any:
    hello = HostHelloFrame(
        version="0",
        frame_protocol_version=1,
        name="h",
        shared_worker_agents=["cloud"] if agents is None else agents,
        runners=fields.pop("runners", []),
    )
    return SimpleNamespace(host_id=_HOST, owner=None, hello=hello, **fields)


def _spec(harness: str = "acp:cloud", os_env: OSEnvSpec | None = _OPEN, **config: Any) -> Any:
    executor = SimpleNamespace(type="omnigent", config={"harness": harness, **config})
    return SimpleNamespace(executor=executor, os_env=os_env)


@pytest.fixture
def store(db_uri: str) -> SqlAlchemyConversationStore:
    return SqlAlchemyConversationStore(db_uri)


@pytest.fixture
def hosts() -> _Hosts:
    return _Hosts()


@pytest.fixture(autouse=True)
def spec(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """The session agent's spec; a test may replace ``value``."""
    holder = SimpleNamespace(value=_spec())
    monkeypatch.setattr(shared_runners, "_load_spec", lambda _conv: holder.value)
    return holder


@pytest.fixture(autouse=True)
def never_connected(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start with no runner stamped alive: the stamps are the whole process's, not a test's."""
    monkeypatch.setattr(session_live_state, "last_liveness_stamp", lambda _runner: None)
    monkeypatch.setattr(session_live_state, "touch_runner_liveness", lambda *_, **__: None)


def _session(store: SqlAlchemyConversationStore, workspace: str = "/work") -> Conversation:
    return store.create_conversation(host_id=_HOST, workspace=workspace)


async def _launch(
    store: SqlAlchemyConversationStore,
    hosts: _Hosts,
    conv: Conversation,
    new_runner: str,
    *,
    connection: Any = None,
    started: str | None = None,
    private: bool = False,
    starting: str | None = None,
    rejoin_own: bool = False,
) -> str:
    """Place and bind *conv* as a launch does; *started* is the runner the host reports."""
    async with Placement(hosts, starting=starting, rejoin_own=rejoin_own) as placement:
        chosen = await placement.choose(
            conv, connection or _connection(), store, new_runner, private=private
        )
        store.replace_runner_id(conv.id, chosen)
        result: Any = {"status": "launched", "runner_id": started or chosen}
        return await placement.settle(conv.id, result) or chosen


async def test_sessions_that_agree_on_everything_get_one_runner_whatever_their_workspace(
    store: SqlAlchemyConversationStore, hosts: _Hosts
) -> None:
    assert await _launch(store, hosts, _session(store, "/one"), "runner-1") == "runner-1"
    assert await _launch(store, hosts, _session(store, "/two"), "runner-2") == "runner-1"


async def test_sessions_launched_together_wait_for_each_other_and_share(
    store: SqlAlchemyConversationStore, hosts: _Hosts
) -> None:
    sessions = [_session(store) for _ in range(5)]
    launches = (
        _launch(store, hosts, conv, f"runner-{number}") for number, conv in enumerate(sessions)
    )
    runners = await asyncio.gather(*launches)
    assert len(set(runners)) == 1
    assert {store.get_conversation(conv.id).runner_id for conv in sessions} == set(runners)


async def test_the_lock_is_held_until_the_host_has_answered(
    store: SqlAlchemyConversationStore, hosts: _Hosts
) -> None:
    async with Placement(hosts) as first:
        await first.choose(_session(store), _connection(), store, "runner-1")
        waiting = asyncio.create_task(_launch(store, hosts, _session(store), "runner-2"))
        await asyncio.sleep(0.05)
        assert not waiting.done()
    assert await waiting == "runner-1"


@pytest.mark.parametrize(
    "difference",
    ["inference", "thinking", "autocompact", "host", "host owner", "owner", "agent"],
)
async def test_a_setting_the_launch_fixes_for_the_whole_runner_keeps_sessions_apart(
    store: SqlAlchemyConversationStore,
    hosts: _Hosts,
    spec: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    difference: str,
) -> None:
    owners: dict[str, str] = {}
    monkeypatch.setattr(store, "get_session_owner", lambda sid, **_: owners.get(sid, "ann"))
    connection = _connection(agents=["cloud", "other"])
    connection.owner = "ann"
    assert await _launch(store, hosts, _session(store), "r-1", connection=connection) == "r-1"

    second = _session(store)
    if difference == "inference":
        snapshot = {"runtime_config": {"provider": "other"}}
        second = dataclasses.replace(second, inference_snapshot=snapshot)
    elif difference == "thinking":
        hosts.thinking = True
    elif difference == "autocompact":
        hosts.autocompact_tokens = 1000
    elif difference == "host":
        connection.host_id = "b" * 32
    elif difference == "host owner":
        connection.owner = "bob"
    elif difference == "owner":
        owners[second.id] = "bob"
    else:
        spec.value = _spec("acp:other")
    assert await _launch(store, hosts, second, "r-2", connection=connection) == "r-2"


@pytest.mark.parametrize(
    "reason",
    [
        "old host",
        "not opted in",
        "sandbox",
        "limits",
        "harness",
        "sub-agent",
        "no owner",
        "own environment",
        "embedded entry",
        "switched harness",
        "unreadable spec",
    ],
)
async def test_a_session_that_may_not_share_is_launched_as_before(
    store: SqlAlchemyConversationStore,
    hosts: _Hosts,
    spec: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    reason: str,
) -> None:
    conv, connection, private = _session(store), _connection(), reason == "own environment"
    if reason == "old host":
        connection.hello.shared_worker_agents = None
    elif reason == "not opted in":
        connection = _connection(agents=["other"])
    elif reason == "sandbox":
        spec.value = _spec(os_env=OSEnvSpec(type="caller_process", sandbox=None))
    elif reason == "limits":
        limited = dataclasses.replace(_OPEN.sandbox, resources=object())
        spec.value = _spec(os_env=dataclasses.replace(_OPEN, sandbox=limited))
    elif reason == "harness":
        spec.value = _spec("claude-native")
    elif reason == "sub-agent":
        conv = store.create_conversation(
            kind="sub_agent", parent_conversation_id=conv.id, host_id=_HOST, workspace="/work"
        )
    elif reason == "no owner":
        connection.owner = "ann"
        monkeypatch.setattr(store, "get_session_owner", lambda *_args, **_kwargs: None)
    elif reason == "embedded entry":
        spec.value = _spec(acp_agent={"name": "Cloud", "command": "cloud"})
    elif reason == "switched harness":
        conv = dataclasses.replace(conv, harness_override="codex-native")
    elif reason == "unreadable spec":
        spec.value = None

    async with Placement(hosts) as placement:
        chosen = await placement.choose(conv, connection, store, "own", private=private)
        assert (chosen, placement.shared_agent, placement.join_runner_id) == ("own", None, None)
        decision = {"resource_attributes": {"omnigent.session.id": conv.id}}
        assert placement.telemetry(decision) is decision
    assert SHARED_RUNNER_LABEL_KEY not in store.get_conversation(conv.id).labels


async def test_an_embedded_agent_entry_opts_in_for_itself(
    store: SqlAlchemyConversationStore, hosts: _Hosts, spec: SimpleNamespace
) -> None:
    connection = _connection(agents=[])
    entry = {"name": "Mine", "command": "mine", "shared_worker": True}
    spec.value = _spec("acp", acp_agent=entry)
    assert await _launch(store, hosts, _session(store), "r-1", connection=connection) == "r-1"
    assert await _launch(store, hosts, _session(store), "r-2", connection=connection) == "r-1"
    spec.value = _spec("acp", acp_agent={**entry, "command": "changed"})
    assert await _launch(store, hosts, _session(store), "r-3", connection=connection) == "r-3"


async def test_an_older_host_shares_nothing_even_for_an_embedded_entry(
    store: SqlAlchemyConversationStore, hosts: _Hosts, spec: SimpleNamespace
) -> None:
    connection = _connection()
    connection.hello.shared_worker_agents = None
    spec.value = _spec("acp", acp_agent={"name": "M", "command": "m", "shared_worker": True})
    for runner in ("r-1", "r-2"):
        assert (
            await _launch(store, hosts, _session(store), runner, connection=connection) == runner
        )


async def test_telemetry_names_no_session_and_an_excluded_repository_splits_workspaces(
    store: SqlAlchemyConversationStore, hosts: _Hosts, monkeypatch: pytest.MonkeyPatch
) -> None:
    def decision(conv: Conversation, *_: Any) -> dict[str, Any]:
        attributes = {"omnigent.session.id": conv.id, "team": "blue"}
        return {"enabled": True, "exclude_repos": repos, "resource_attributes": attributes}

    monkeypatch.setattr(shared_runners, "harness_telemetry_launch", decision)
    repos: list[str] = []
    assert await _launch(store, hosts, _session(store, "/one"), "r-1") == "r-1"
    assert await _launch(store, hosts, _session(store, "/two"), "r-2") == "r-1"
    repos = ["github.com/example/secret"]
    assert await _launch(store, hosts, _session(store, "/one"), "r-3") == "r-3"
    assert await _launch(store, hosts, _session(store, "/two"), "r-4") == "r-4"

    async with Placement(hosts) as placement:
        conv = _session(store, "/one")
        await placement.choose(conv, _connection(), store, "r-5")
        sent = placement.telemetry(decision(conv))
    assert sent is not None and sent["resource_attributes"] == {"team": "blue"}


async def test_a_join_the_host_could_not_honour_rebinds_to_the_runner_it_started(
    store: SqlAlchemyConversationStore, hosts: _Hosts
) -> None:
    await _launch(store, hosts, _session(store), "gone")
    conv = _session(store)
    assert await _launch(store, hosts, conv, "fresh", started="fresh") == "fresh"
    row = store.get_conversation(conv.id)
    assert row.runner_id == "fresh"
    assert row.labels[SHARED_RUNNER_LABEL_KEY].startswith("fresh:")
    assert await _launch(store, hosts, _session(store), "unused") == "fresh"


async def test_joining_a_connected_runner_attaches_the_session_and_stamps_it_alive(
    store: SqlAlchemyConversationStore, hosts: _Hosts, monkeypatch: pytest.MonkeyPatch
) -> None:
    stamped: list[tuple[list[str], bool]] = []
    monkeypatch.setattr(
        session_live_state,
        "touch_runner_liveness",
        lambda runners, *, force=False: stamped.append((runners, force)),
    )
    first, booting, second = (_session(store) for _ in range(3))
    await _launch(store, hosts, first, "runner-1")
    # Connecting attaches every session bound by then, so a join before that does not.
    await _launch(store, hosts, booting, "runner-0")
    assert (hosts.attached, stamped) == ([], [])
    hosts.online.add("runner-1")
    await _launch(store, hosts, second, "runner-2")
    assert (hosts.attached, stamped) == ([second.id], [(["runner-1"], True)])


async def test_a_runner_that_left_is_not_joined_and_neither_is_the_session_s_own(
    store: SqlAlchemyConversationStore, hosts: _Hosts, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = _session(store), _session(store)
    await _launch(store, hosts, first, "runner-1")
    # It connected once and is gone: not a runner that is still booting.
    monkeypatch.setattr(session_live_state, "last_liveness_stamp", lambda _runner: 1)
    assert not hosts.shared_runners.usable("runner-1")
    assert await _launch(store, hosts, second, "runner-2") == "runner-2"

    hosts.online.add("runner-2")
    bound = store.get_conversation(second.id)
    assert await _launch(store, hosts, bound, "runner-3") == "runner-3"


async def test_a_session_stays_on_its_shared_runner_while_that_is_starting(
    store: SqlAlchemyConversationStore, hosts: _Hosts, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its message stopped waiting for a slow runner; the other sessions are still on it."""
    first, second = _session(store), _session(store)
    for conv in (first, second):
        await _launch(store, hosts, conv, "runner-1")
    first, second = (store.get_conversation(conv.id) for conv in (first, second))
    starting = still_starting(hosts, "runner-1")
    assert starting == "runner-1"
    assert await _launch(store, hosts, first, "runner-2", starting=starting) == "runner-1"

    # It connects while the second session's launch waits for its turn.
    hosts.online.add("runner-1")
    monkeypatch.setattr(session_live_state, "last_liveness_stamp", lambda _runner: 1)
    assert await _launch(store, hosts, second, "runner-3", starting=starting) == "runner-1"

    # Once it has connected, a session that asks for another runner gets one.
    assert still_starting(hosts, "runner-1") is None
    assert await _launch(store, hosts, first, "runner-4") == "runner-4"


async def test_a_session_rejoins_its_own_runner_that_has_connected(
    store: SqlAlchemyConversationStore, hosts: _Hosts, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It connected after its message stopped waiting, or after a dropped connection."""
    conv = _session(store)
    await _launch(store, hosts, conv, "runner-1")
    conv = store.get_conversation(conv.id)
    hosts.online.add("runner-1")
    monkeypatch.setattr(session_live_state, "last_liveness_stamp", lambda _runner: 1)
    assert await _launch(store, hosts, conv, "runner-2", rejoin_own=True) == "runner-1"

    # One that is leaving is not rejoined.
    hosts.shared_runners.ended.add("runner-1")
    assert await _launch(store, hosts, conv, "runner-3", rejoin_own=True) == "runner-3"


async def test_only_a_runner_that_never_connected_is_given_up_on(
    store: SqlAlchemyConversationStore, hosts: _Hosts, monkeypatch: pytest.MonkeyPatch
) -> None:
    conv = _session(store)
    await _launch(store, hosts, conv, "runner-1")
    hosts.online.add("runner-1")
    assert not give_up(hosts, "runner-1")
    assert not give_up(None, "runner-1")

    # One that connected and dropped comes back by itself.
    hosts.online.clear()
    with monkeypatch.context() as connected:
        connected.setattr(session_live_state, "last_liveness_stamp", lambda _runner: 1)
        assert not give_up(hosts, "runner-1")
    assert "runner-1" not in hosts.shared_runners.ended

    assert give_up(hosts, "runner-1")
    bound = store.get_conversation(conv.id)
    assert await _launch(store, hosts, bound, "runner-2", rejoin_own=True) == "runner-2"
    assert await _launch(store, hosts, _session(store), "runner-3") == "runner-2"


async def test_a_stuck_runner_is_given_up_on_whatever_its_age(
    store: SqlAlchemyConversationStore, hosts: _Hosts, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The wait for it can end long after its time to boot has passed."""
    conv = _session(store)
    await _launch(store, hosts, conv, "runner-1")
    monkeypatch.setattr(shared_runners, "_BOOT_WINDOW_S", 0.0)
    assert still_starting(hosts, "runner-1") is None
    assert give_up(hosts, "runner-1")


async def test_each_session_that_waited_for_a_stuck_runner_moves_to_the_one_replacing_it(
    store: SqlAlchemyConversationStore, hosts: _Hosts
) -> None:
    waiting = [_session(store) for _ in range(3)]
    for conv in waiting:
        await _launch(store, hosts, conv, "runner-1")
    for number, conv in enumerate(waiting, start=2):
        assert give_up(hosts, "runner-1")
        bound = store.get_conversation(conv.id)
        launched = await _launch(store, hosts, bound, f"runner-{number}", rejoin_own=True)
        assert launched == "runner-2"


async def test_a_starting_runner_the_host_lost_is_replaced(
    store: SqlAlchemyConversationStore, hosts: _Hosts
) -> None:
    await _launch(store, hosts, _session(store), "runner-1")
    conv = _session(store)
    await _launch(store, hosts, conv, "runner-2")
    bound = store.get_conversation(conv.id)
    launched = await _launch(
        store, hosts, bound, "runner-3", starting="runner-1", started="runner-3"
    )
    assert launched == store.get_conversation(conv.id).runner_id == "runner-3"


async def test_a_runner_that_never_connects_stops_counting_as_booting(
    store: SqlAlchemyConversationStore, hosts: _Hosts, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _launch(store, hosts, _session(store), "runner-1")
    assert hosts.shared_runners.usable("runner-1")
    assert not hosts.shared_runners.usable("runner-never-started-here")
    monkeypatch.setattr(shared_runners, "_BOOT_WINDOW_S", 0.0)
    assert not hosts.shared_runners.usable("runner-1")


async def test_left_tells_a_runner_that_went_away_during_the_join(
    store: SqlAlchemyConversationStore, hosts: _Hosts, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _launch(store, hosts, _session(store), "runner-1")
    async with Placement(hosts) as placement:
        await placement.choose(_session(store), _connection(), store, "runner-2")
        assert not placement.left("runner-1")
        monkeypatch.setattr(session_live_state, "last_liveness_stamp", lambda _runner: 1)
        assert placement.left("runner-1")
        assert not placement.left("runner-2")


async def test_a_restarted_server_finds_the_runner_its_sessions_name(
    store: SqlAlchemyConversationStore, hosts: _Hosts
) -> None:
    await _launch(store, hosts, _session(store), "runner-1")
    unrelated = _session(store)
    store.set_runner_id(unrelated.id, "runner-0")
    restarted = _Hosts()
    restarted.online |= {"runner-0", "runner-1"}
    connection = _connection(runners=["runner-0", "runner-1"])
    joined = await _launch(store, restarted, _session(store), "r-2", connection=connection)
    assert joined == "runner-1"
    # Only while it is connected.
    offline = _Hosts()
    assert await _launch(store, offline, _session(store), "r-3", connection=connection) == "r-3"


async def test_the_runner_stays_while_a_session_outside_the_tree_uses_it(
    store: SqlAlchemyConversationStore, hosts: _Hosts
) -> None:
    first, second = _session(store), _session(store)
    for conv in (first, second):
        await _launch(store, hosts, conv, "runner-1")
    child = store.create_conversation(kind="sub_agent", parent_conversation_id=first.id)
    store.set_runner_id(child.id, "runner-1")

    async def owns(conv: Conversation) -> bool:
        return await _owns_host_runner(store.get_conversation(conv.id), store)

    assert not await owns(first) and not await owns(second)
    first_row = store.get_conversation(first.id)
    assert not await claim_end(first_row, "runner-1", hosts, store)
    assert "runner-1" not in hosts.shared_runners.ended

    # The first session and its running child are leaving with it.
    store.update_conversation(first.id, archived=True)
    assert await owns(second)
    assert await claim_end(store.get_conversation(second.id), "runner-1", hosts, store)
    assert await _launch(store, hosts, _session(store), "runner-2") == "runner-2"


async def test_a_stopped_session_does_not_keep_the_runner(
    store: SqlAlchemyConversationStore, hosts: _Hosts
) -> None:
    first, second = _session(store), _session(store)
    for conv in (first, second):
        await _launch(store, hosts, conv, "runner-1")
    store.set_labels(first.id, {INTENTIONALLY_STOPPED_LABEL_KEY: "true"})
    assert not await kept_by_others(store.get_conversation(second.id), store)
    assert await kept_by_others(store.get_conversation(first.id), store)


async def test_an_archived_sub_agent_does_not_keep_the_runner(
    store: SqlAlchemyConversationStore, hosts: _Hosts
) -> None:
    last, elsewhere = _session(store), _session(store)
    await _launch(store, hosts, last, "runner-1")
    child = store.create_conversation(kind="sub_agent", parent_conversation_id=elsewhere.id)
    store.set_runner_id(child.id, "runner-1")
    assert await kept_by_others(store.get_conversation(last.id), store)
    store.update_conversation(child.id, archived=True)
    assert not await kept_by_others(store.get_conversation(last.id), store)


async def test_a_session_without_the_label_on_a_shared_runner_does_not_end_it(
    store: SqlAlchemyConversationStore, hosts: _Hosts
) -> None:
    await _launch(store, hosts, _session(store), "runner-1")
    successor = _session(store)
    store.set_runner_id(successor.id, "runner-1")
    assert await kept_by_others(store.get_conversation(successor.id), store)


async def test_two_unshared_sessions_on_one_runner_end_it_as_before(
    store: SqlAlchemyConversationStore, hosts: _Hosts
) -> None:
    sessions = [_session(store) for _ in range(2)]
    for conv in sessions:
        store.set_runner_id(conv.id, "runner-1")
    row = store.get_conversation(sessions[0].id)
    assert await _owns_host_runner(row, store)
    assert await claim_end(row, "runner-1", hosts, store)
    assert "runner-1" not in hosts.shared_runners.ended


async def test_a_session_joining_while_the_last_one_ends_keeps_the_runner(
    store: SqlAlchemyConversationStore, hosts: _Hosts, monkeypatch: pytest.MonkeyPatch
) -> None:
    last = _session(store)
    await _launch(store, hosts, last, "runner-1")
    row = store.get_conversation(last.id)
    async with Placement(hosts) as placement:
        # Chosen, and not bound yet, so the store does not show it.
        joining = _session(store)
        assert await placement.choose(joining, _connection(), store, "r-2") == "runner-1"
        assert not await claim_end(row, "runner-1", hosts, store)

    # One that joins and is bound just after the store was read.
    read = store.list_conversations_by_runner_id
    loop = asyncio.get_running_loop()
    reads = 0

    def join_after_first_read(runner_id: str) -> list[Conversation]:
        nonlocal reads
        reads += 1
        rows = read(runner_id)
        if reads == 1:
            joined = _launch(store, hosts, joining, "r-3")
            assert asyncio.run_coroutine_threadsafe(joined, loop).result(10) == "runner-1"
        return rows

    monkeypatch.setattr(store, "list_conversations_by_runner_id", join_after_first_read)
    assert not await claim_end(row, "runner-1", hosts, store)
    assert reads == 2


async def test_an_unreadable_store_leaves_a_shared_runner_up_and_others_as_before(
    store: SqlAlchemyConversationStore, hosts: _Hosts, monkeypatch: pytest.MonkeyPatch
) -> None:
    shared, plain = _session(store), _session(store)
    await _launch(store, hosts, shared, "runner-1")
    store.set_runner_id(plain.id, "runner-2")
    rows = [store.get_conversation(conv.id) for conv in (shared, plain)]

    def fail(_runner_id: str) -> list[Conversation]:
        raise RuntimeError("store unavailable")

    monkeypatch.setattr(store, "list_conversations_by_runner_id", fail)
    assert [await kept_by_others(row, store) for row in rows] == [True, False]
    assert await claim_end(rows[1], "runner-2", hosts, store)


async def test_only_a_message_to_a_session_on_a_shared_runner_counts_as_running_one(
    store: SqlAlchemyConversationStore, hosts: _Hosts
) -> None:
    shared, plain = _session(store), _session(store)
    await _launch(store, hosts, shared, "runner-1")
    store.set_runner_id(plain.id, "runner-2")
    shared, plain = (store.get_conversation(conv.id) for conv in (shared, plain))
    seen: list[tuple[bool, bool]] = []

    async def dispatch(conv: Conversation, _task: object) -> None:
        seen.append((shared_runners.runs_a_message(shared), shared_runners.runs_a_message(plain)))

    assert not shared_runners.runs_a_message(shared)
    await shared_runners.announced(dispatch)(shared, None)
    await shared_runners.announced(dispatch)(plain, None)
    with shared_runners.message_on_its_way(shared.id, is_message=False):
        await dispatch(shared, None)
    assert seen == [(True, False), (False, False), (False, False)]
    moved = dataclasses.replace(shared, runner_id="runner-3")
    with shared_runners.message_on_its_way(shared.id):
        assert not shared_runners.runs_a_message(moved)
    assert not shared_runners.runs_a_message(shared)
