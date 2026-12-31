"""Unit tests for :mod:`omnigent.server.hot_read_cache` and harness/negative caching."""

from __future__ import annotations

import asyncio
import uuid
from pathlib import Path

import pytest

from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.hot_read_cache import (
    AsyncResponseCache,
    SpawnTreeUsageCache,
    TtlLruCache,
    hot_read_cache_ttl_s,
)
from omnigent.stores.conversation_store import SpawnTreeUsage


def test_ttl_lru_cache_hit_expiry_lru_and_generation_guard() -> None:
    now = 10.0
    cache: TtlLruCache[tuple[str, str], str] = TtlLruCache(
        ttl_s=2.0,
        max_entries=2,
        clock=lambda: now,
    )

    gen = cache.generation()
    cache.put(("ws1", "a"), "val_a", generation=gen)
    assert cache.get(("ws1", "a")) == (True, "val_a")
    assert cache.get(("ws2", "a")) == (False, None)

    # Touch "a", insert "b" and "c" -> "b" is evicted (LRU), "a" and "c" remain.
    cache.put(("ws1", "b"), "val_b")
    assert cache.get(("ws1", "a")) == (True, "val_a")
    cache.put(("ws1", "c"), "val_c")
    assert cache.get(("ws1", "b")) == (False, None)
    assert cache.get(("ws1", "a")) == (True, "val_a")
    assert cache.get(("ws1", "c")) == (True, "val_c")

    # Generation guard: an in-flight read captured before invalidate cannot write stale data.
    stale_gen = cache.generation()
    cache.invalidate(("ws1", "a"))
    cache.put(("ws1", "a"), "stale_a", generation=stale_gen)
    assert cache.get(("ws1", "a")) == (False, None)

    # TTL expiration.
    now += 2.0
    assert cache.get(("ws1", "c")) == (False, None)


def test_hot_read_cache_ttl_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OMNIGENT_HOT_READ_CACHE_TTL_S", "0")
    assert hot_read_cache_ttl_s() == 0.0
    monkeypatch.setenv("OMNIGENT_HOT_READ_CACHE_TTL_S", "5.5")
    assert hot_read_cache_ttl_s() == 5.5
    monkeypatch.setenv("OMNIGENT_HOT_READ_CACHE_TTL_S", "not-a-number")
    assert hot_read_cache_ttl_s() == 2.0


def test_spawn_tree_usage_cache_incremental_update_matches_full_recompute() -> None:
    now = 50.0
    cache = SpawnTreeUsageCache(ttl_s=5.0, clock=lambda: now)

    rows = [
        SpawnTreeUsage(
            id="root",
            parent_conversation_id=None,
            session_usage={
                "input_tokens": 100,
                "output_tokens": 50,
                "total_tokens": 150,
                "total_cost_usd": 0.10,
                "by_model": {"m1": {"input_tokens": 100, "output_tokens": 50, "cost_usd": 0.10}},
            },
        ),
        SpawnTreeUsage(
            id="child",
            parent_conversation_id="root",
            session_usage={
                "input_tokens": 200,
                "output_tokens": 100,
                "total_tokens": 300,
                "total_cost_usd": 0.25,
                "by_model": {"m1": {"input_tokens": 200, "output_tokens": 100, "cost_usd": 0.25}},
            },
        ),
        SpawnTreeUsage(
            id="grandchild",
            parent_conversation_id="child",
            session_usage={
                "input_tokens": 50,
                "output_tokens": 25,
                "total_tokens": 75,
                "total_cost_usd": 0.05,
                "by_model": {"m2": {"input_tokens": 50, "output_tokens": 25, "cost_usd": 0.05}},
            },
        ),
    ]
    gen = cache.generation()
    cache.put_tree("ws1", "root", rows, generation=gen)

    hit, root_usage, tree = cache.get_subtree_usage("ws1", "root", "root")
    assert hit is True
    assert tree is not None and len(tree) == 3
    assert root_usage["input_tokens"] == 350
    assert root_usage["output_tokens"] == 175
    assert pytest.approx(root_usage["total_cost_usd"]) == 0.40
    assert root_usage["by_model"]["m1"]["input_tokens"] == 300
    assert root_usage["by_model"]["m2"]["input_tokens"] == 50

    # Mutating the returned dict must NOT corrupt cached sums (defensive copy).
    root_usage["input_tokens"] = 999999
    root_usage["by_model"]["m1"]["input_tokens"] = 999999
    hit2, root_usage_again, _ = cache.get_subtree_usage("ws1", "root", "root")
    assert hit2 is True
    assert root_usage_again["input_tokens"] == 350
    assert root_usage_again["by_model"]["m1"]["input_tokens"] == 300

    # Incremental update on grandchild must invalidate grandchild -> child -> root sums.
    updated = cache.update_node_usage(
        "ws1",
        "grandchild",
        {
            "input_tokens": 150,
            "output_tokens": 75,
            "total_tokens": 225,
            "total_cost_usd": 0.15,
            "by_model": {"m2": {"input_tokens": 150, "output_tokens": 75, "cost_usd": 0.15}},
        },
        root_id="root",
    )
    assert updated is True

    _, new_root, _ = cache.get_subtree_usage("ws1", "root", "root")
    _, new_child, _ = cache.get_subtree_usage("ws1", "root", "child")
    _, new_grandchild, _ = cache.get_subtree_usage("ws1", "root", "grandchild")
    assert new_grandchild["input_tokens"] == 150
    assert new_child["input_tokens"] == 350
    assert new_root["input_tokens"] == 450
    assert pytest.approx(new_root["total_cost_usd"]) == 0.50

    # Workspace isolation.
    miss, _, _ = cache.get_subtree_usage("ws2", "root", "root")
    assert miss is False

    # Evicting one conversation invalidates its tree.
    cache.invalidate_conversation("ws1", "grandchild")
    miss2, _, _ = cache.get_subtree_usage("ws1", "root", "root")
    assert miss2 is False


def test_agent_cache_harness_and_negative_cache_invalidation(tmp_path: Path) -> None:
    class _BrokenArtifactStore:
        def get(self, location: str) -> bytes:
            raise FileNotFoundError(location)

    cache = AgentCache(
        artifact_store=_BrokenArtifactStore(),  # type: ignore[arg-type]
        cache_dir=tmp_path,
    )

    assert cache.try_get_cached_harness("agent_1", "loc/v1", None) == (False, None)
    cache.cache_harness("agent_1", "loc/v1", None, "claude-native")
    assert cache.try_get_cached_harness("agent_1", "loc/v1", None) == (True, "claude-native")
    # Different bundle location misses.
    assert cache.try_get_cached_harness("agent_1", "loc/v2", None) == (False, None)

    # Negative cache prevents repeated failed bundle loads during metadata projection.
    cache.record_spec_load_failure("agent_2", "missing/bundle")
    assert cache.try_get_cached_harness("agent_2", "missing/bundle", None) == (True, None)

    # Eviction clears both positive and negative harness entries.
    cache.evict("agent_1")
    cache.evict("agent_2")
    assert cache.try_get_cached_harness("agent_1", "loc/v1", None) == (False, None)
    assert cache.try_get_cached_harness("agent_2", "missing/bundle", None) == (False, None)


def test_ttl_lru_cache_update_if_present() -> None:
    now = 10.0
    cache: TtlLruCache[str, dict[str, str]] = TtlLruCache(
        ttl_s=2.0,
        max_entries=4,
        clock=lambda: now,
    )
    assert cache.update_if_present("missing", lambda d: {**d, "k": "v"}) is False

    cache.put("a", {"k": "1"})
    gen_before = cache.generation()
    now += 1.0
    assert cache.update_if_present("a", lambda d: {**d, "k": "2"}) is True
    assert cache.generation() > gen_before
    assert cache.get("a") == (True, {"k": "2"})

    # Refresh preserves original expiry (12.0), never extending past TTL.
    now += 0.5
    assert cache.get("a") == (True, {"k": "2"})

    # Past original 12.0 deadline -> expired rather than extended to 13.0.
    now += 0.6
    assert cache.get("a") == (False, None)
    assert cache.update_if_present("a", lambda d: {**d, "k": "3"}) is False
    assert cache.get("a") == (False, None)


@pytest.mark.asyncio
async def test_async_response_cache_coalescing_generation_and_cancellation() -> None:
    now = 100.0
    cache: AsyncResponseCache[str] = AsyncResponseCache(
        max_entries=8, max_ttl_s=1.5, clock=lambda: now
    )
    calls = 0
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_loader() -> tuple[bytes, bool]:
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return f'{{"call":{calls}}}'.encode(), True

    # Two concurrent callers coalesce; cancelling caller 1 must not abort caller 2.
    t1 = asyncio.create_task(cache.get_or_load("k1", generation=(1,), loader=slow_loader))
    await started.wait()
    t2 = asyncio.create_task(cache.get_or_load("k1", generation=(1,), loader=slow_loader))
    await asyncio.sleep(0)
    t1.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t1
    release.set()
    assert await t2 == b'{"call":1}'
    assert calls == 1

    # Warm hit with same generation serves cached bytes without invoking loader.
    async def should_not_run() -> tuple[bytes, bool]:
        raise AssertionError("loader should not be called on cache hit")

    assert await cache.get_or_load("k1", generation=(1,), loader=should_not_run) == b'{"call":1}'

    # Generation bump immediately misses and reloads.
    async def fast_loader() -> tuple[bytes, bool]:
        nonlocal calls
        calls += 1
        return f'{{"call":{calls}}}'.encode(), True

    assert await cache.get_or_load("k1", generation=(2,), loader=fast_loader) == b'{"call":2}'
    assert calls == 2

    # cacheable=False is never stored in the TTL cache.
    async def uncacheable_loader() -> tuple[bytes, bool]:
        nonlocal calls
        calls += 1
        return f'{{"call":{calls}}}'.encode(), False

    assert (
        await cache.get_or_load("k2", generation=(2,), loader=uncacheable_loader) == b'{"call":3}'
    )
    assert (
        await cache.get_or_load("k2", generation=(2,), loader=uncacheable_loader) == b'{"call":4}'
    )


@pytest.mark.asyncio
async def test_async_response_cache_runs_one_load_per_key_while_generation_moves() -> None:
    """Writes during a load queue one shared fresh load, not one load per waiting reader."""
    cache: AsyncResponseCache[str] = AsyncResponseCache(max_entries=8, max_ttl_s=60.0)
    generation = 0
    running = 0
    most_running = 0
    loads: list[int] = []
    gates = [asyncio.Event(), asyncio.Event()]

    async def loader() -> tuple[bytes, bool]:
        nonlocal running, most_running
        seen = generation
        gate = gates[len(loads)]
        loads.append(seen)
        running += 1
        most_running = max(most_running, running)
        await gate.wait()
        running -= 1
        return str(seen).encode(), True

    async def read() -> bytes:
        return await cache.get_or_load("k", generation=(generation,), loader=loader)

    first = asyncio.create_task(read())
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert loads == [0]

    waiting: list[tuple[int, asyncio.Task[bytes]]] = []
    for generation in range(1, 29):
        waiting.append((generation, asyncio.create_task(read())))
        await asyncio.sleep(0)
    # A cancelled reader must not take the shared load down with it.
    waiting[0][1].cancel()
    assert loads == [0]

    gates[0].set()
    assert await first == b"0"
    gates[1].set()
    for asked_at, task in waiting[1:]:
        # Every reader gets state at least as new as when it asked.
        assert int(await task) >= asked_at
    assert loads == [0, 28]
    assert most_running == 1
    # The shared result is cached under the newest generation that joined it.
    assert await read() == b"28"
    assert loads == [0, 28]


@pytest.mark.asyncio
async def test_async_response_cache_queued_load_survives_a_failed_one() -> None:
    cache: AsyncResponseCache[str] = AsyncResponseCache(max_entries=8, max_ttl_s=60.0)
    release = asyncio.Event()

    async def failing() -> tuple[bytes, bool]:
        await release.wait()
        raise RuntimeError("boom")

    async def working() -> tuple[bytes, bool]:
        return b"ok", True

    first = asyncio.create_task(cache.get_or_load("k", generation=(1,), loader=failing))
    await asyncio.sleep(0)
    second = asyncio.create_task(cache.get_or_load("k", generation=(2,), loader=working))
    await asyncio.sleep(0)
    release.set()
    with pytest.raises(RuntimeError, match="boom"):
        await first
    assert await second == b"ok"


@pytest.mark.asyncio
async def test_async_response_cache_queued_load_does_not_wait_forever_for_a_stuck_one() -> None:
    cache: AsyncResponseCache[str] = AsyncResponseCache(max_ttl_s=60.0, max_queue_wait_s=0.0)
    release = asyncio.Event()

    async def stuck() -> tuple[bytes, bool]:
        await release.wait()
        return b"old", True

    async def working() -> tuple[bytes, bool]:
        return b"new", True

    first = asyncio.create_task(cache.get_or_load("k", generation=(1,), loader=stuck))
    await asyncio.sleep(0)
    assert await cache.get_or_load("k", generation=(2,), loader=working) == b"new"
    assert not first.done()
    release.set()
    assert await first == b"old"


def test_spawn_tree_usage_cache_generation_guard_and_non_extending_ttl() -> None:
    now = 10.0
    cache = SpawnTreeUsageCache(ttl_s=2.0, clock=lambda: now)
    row_v1 = [
        SpawnTreeUsage(id="root", parent_conversation_id=None, session_usage={"input_tokens": 10})
    ]
    row_v2 = [
        SpawnTreeUsage(id="root", parent_conversation_id=None, session_usage={"input_tokens": 20})
    ]

    # Capture generation before an invalidation/write; stale put_tree MUST be dropped.
    stale_gen = cache.generation()
    cache.put_tree("ws1", "root", row_v2)
    cache.invalidate_root("ws1", "root")
    cache.put_tree("ws1", "root", row_v1, generation=stale_gen)
    hit, _, _ = cache.get_subtree_usage("ws1", "root", "root")
    assert hit is False

    # Fresh put_tree succeeds, and update_node_usage preserves original expiry (12.0).
    fresh_gen = cache.generation()
    cache.put_tree("ws1", "root", row_v1, generation=fresh_gen)
    now += 1.0
    assert cache.update_node_usage("ws1", "root", {"input_tokens": 99}, root_id="root") is True
    hit_mid, usage_mid, _ = cache.get_subtree_usage("ws1", "root", "root")
    assert hit_mid is True and usage_mid["input_tokens"] == 99

    # Advancing past original 12.0 deadline expires the tree (was NOT extended to 13.0).
    now += 1.1
    hit_expired, _, _ = cache.get_subtree_usage("ws1", "root", "root")
    assert hit_expired is False


def test_store_hot_read_caches_invalidation_deep_copy_and_ttl_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

    db_uri = f"sqlite:///{tmp_path / 'cache.db'}"
    monkeypatch.setenv("OMNIGENT_HOT_READ_CACHE_TTL_S", "5")
    conv_store = SqlAlchemyConversationStore(db_uri)
    agent_store = SqlAlchemyAgentStore(db_uri)

    aid = uuid.uuid4().hex
    agent_store.create_user_agent(aid, "demo", f"{aid}/x", owner="alice")
    # Warm agent cache before binding conversation -> Agent.session_id must refresh.
    agent_before = agent_store.get(aid)
    assert agent_before is not None and agent_before.session_id is None
    conv = conv_store.create_conversation(
        agent_id=aid,
        title="hello",
        inference_snapshot={"model": {"id": "m1"}},
    )
    conv_store.set_session_state(conv.id, {"nested": {"count": 1}})
    agent_after = agent_store.get(aid)
    assert agent_after is not None and agent_after.session_id == conv.id

    # Deep copy isolation: mutating returned nested dicts must not poison cache.
    c1 = conv_store.get_conversation(conv.id)
    assert c1 is not None
    c1.session_state["nested"]["count"] = 999
    assert c1.inference_snapshot is not None
    c1.inference_snapshot["model"]["id"] = "mutated"
    c2 = conv_store.get_conversation(conv.id)
    assert c2 is not None
    assert c2.session_state["nested"]["count"] == 1
    assert c2.inference_snapshot is not None
    assert c2.inference_snapshot["model"]["id"] == "m1"

    # add_open_question / remove_open_question must invalidate conversation cache.
    conv_store.add_open_question(conv.id, "q1", {"elicitation_id": "q1"})
    c3 = conv_store.get_conversation(conv.id)
    assert c3 is not None and "q1" in c3.open_questions
    conv_store.remove_open_question(conv.id, "q1")
    c4 = conv_store.get_conversation(conv.id)
    assert c4 is not None and c4.open_questions == {}

    # OMNIGENT_HOT_READ_CACHE_TTL_S=0 disables permission hot-read caches too.
    monkeypatch.setenv("OMNIGENT_HOT_READ_CACHE_TTL_S", "0")
    perm_store = SqlAlchemyPermissionStore(db_uri)
    assert perm_store._is_admin_cache.enabled is False
    assert perm_store._list_for_sessions_cache.enabled is False


def test_build_session_list_item_dict_matches_pydantic_model_dump() -> None:
    from omnigent.entities import Conversation
    from omnigent.server.routes._sessions.orchestration import _build_session_list_item
    from omnigent.server.routes._sessions.session_list_items import _build_session_list_item_dict
    from omnigent.server.schemas import SessionFamily
    from omnigent.stores.comment_store import CommentsFingerprint
    from omnigent.stores.permission_store import SessionPermission
    from omnigent.stores.session_pull_request_store import SessionSummary, StoredPullRequest

    conv = Conversation(
        id="conv_1",
        root_conversation_id="conv_1",
        created_at=100,
        updated_at=200,
        agent_id="ag_1",
        title="Demo Session",
        labels={"status.line": "ok"},
        live_status="running",
        runner_id="r1",
        host_id="h1",
        workspace="/workspace/demo",
        git_branch="feat/test",
        session_usage={"input_tokens": 123, "output_tokens": 45},
    )
    grants = [
        SessionPermission(conversation_id="conv_1", user_id="owner@example.test", level=3),
        SessionPermission(conversation_id="conv_1", user_id="peer@example.test", level=1),
    ]
    family = SessionFamily(
        id="fam_1",
        representative_id="conv_1",
        representative_title="Demo Session",
        pinned=True,
        pinned_at="1700000000",
    )
    pull_requests = SessionSummary(
        primary=StoredPullRequest(
            url="https://github.com/example/repo/pull/1",
            provider="github",
            repository="example/repo",
            number=1,
            title="Fix",
            state="OPEN",
            is_draft=False,
            host="github.com",
            relationship="created",
            first_seen_at=1.0,
            last_seen_at=1.0,
        ),
        synced=True,
        additional_numbers=(7,),
    )
    fp = CommentsFingerprint(count=2, last_updated_at=999999)

    model = _build_session_list_item(
        conv,
        agent_names_by_id={"ag_1": "demo-agent"},
        harness="claude-native",
        grants=grants,
        user_id="owner@example.test",
        user_is_admin=False,
        permissions_enabled=True,
        pending_count=1,
        child_session_ids=[],
        comments_fingerprint=fp,
        pull_requests=pull_requests,
    )
    model.family = family
    model.labels["omnigent.pinned"] = "1700000000"
    expected_http = model.model_dump(exclude_none=True)
    expected_http["input_tokens"] = model.input_tokens
    expected_http["output_tokens"] = model.output_tokens

    actual_http = _build_session_list_item_dict(
        conv,
        agent_names_by_id={"ag_1": "demo-agent"},
        harness="claude-native",
        grants=grants,
        user_id="owner@example.test",
        user_is_admin=False,
        permissions_enabled=True,
        pending_count=1,
        child_session_ids=[],
        comments_fingerprint=fp,
        pull_requests=pull_requests,
        family=family,
        exclude_none=True,
    )
    assert actual_http == expected_http

    model.runner_online = True
    model.host_online = True
    expected_ws = model.model_dump(exclude={"search_snippet"})
    actual_ws = _build_session_list_item_dict(
        conv,
        agent_names_by_id={"ag_1": "demo-agent"},
        harness="claude-native",
        grants=grants,
        user_id="owner@example.test",
        user_is_admin=False,
        permissions_enabled=True,
        pending_count=1,
        child_session_ids=[],
        comments_fingerprint=fp,
        pull_requests=pull_requests,
        family=family,
        runner_online=True,
        host_online=True,
        exclude_none=False,
        include_search_snippet=False,
    )
    assert actual_ws == expected_ws


def test_session_list_item_dict_ranks_a_comment_grant_below_the_projects_level() -> None:
    from omnigent.entities import Conversation
    from omnigent.server.auth import LEVEL_COMMENT, LEVEL_MANAGE
    from omnigent.server.routes._sessions.session_list_items import _build_session_list_item_dict
    from omnigent.stores.permission_store import SessionPermission

    row = _build_session_list_item_dict(
        Conversation(
            id="conv_1",
            root_conversation_id="conv_1",
            created_at=100,
            updated_at=200,
            agent_id="ag_1",
        ),
        agent_names_by_id={"ag_1": "demo-agent"},
        grants=[
            SessionPermission(
                conversation_id="conv_1", user_id="peer@example.test", level=LEVEL_COMMENT
            )
        ],
        user_id="peer@example.test",
        user_is_admin=False,
        permissions_enabled=True,
        pending_count=0,
        child_session_ids=[],
        comments_fingerprint=None,
        project_level=LEVEL_MANAGE,
    )
    assert row["permission_level"] == LEVEL_MANAGE


def test_archive_if_runner_and_arm_loop_are_seen_by_the_next_read(tmp_path: Path) -> None:
    from omnigent.stores.conversation_store import LOOP_TIMER_LABEL_KEY
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

    db_uri = f"sqlite:///{tmp_path / 'next_read.db'}"
    store, reader = SqlAlchemyConversationStore(db_uri), SqlAlchemyConversationStore(db_uri)
    session_id = store.create_conversation().id
    row = reader.get_conversation(session_id)
    assert row is not None and not row.archived

    store.arm_loop(session_id, "timer_1")
    row = reader.get_conversation(session_id)
    assert row is not None and row.labels[LOOP_TIMER_LABEL_KEY] == "timer_1"

    assert store.archive_conversation_if_runner(session_id, expected_runner=row) is not None
    row = reader.get_conversation(session_id)
    assert row is not None and row.archived


def test_host_store_mutations_invalidate_conversation_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
    from omnigent.stores.host_store import HostStore

    db_uri = f"sqlite:///{tmp_path / 'host_cache.db'}"
    monkeypatch.setenv("OMNIGENT_HOT_READ_CACHE_TTL_S", "30")
    conv_store = SqlAlchemyConversationStore(db_uri)
    host_store = HostStore(db_uri)

    old_host_id = "1" * 32
    new_host_id = "2" * 32
    host_store.upsert_on_connect(host_id=old_host_id, user_id="alice", name="workstation")
    conv = conv_store.create_conversation(
        title="bound", host_id=old_host_id, workspace="/workspace/demo"
    )
    # Warm conversation cache with old_host_id.
    cached = conv_store.get_conversation(conv.id)
    assert cached is not None and cached.host_id == old_host_id

    # Rotating the host's ID under the same (user_id, name) must invalidate conversation caches.
    host_store.upsert_on_connect(host_id=new_host_id, user_id="alice", name="workstation")
    rotated = conv_store.get_conversation(conv.id)
    assert rotated is not None and rotated.host_id == new_host_id

    # Deleting the host clears conversations.host_id and must invalidate conversation caches.
    host_store.delete_host(new_host_id)
    detached = conv_store.get_conversation(conv.id)
    assert detached is not None and detached.host_id is None
