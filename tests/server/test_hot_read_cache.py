"""Unit tests for :mod:`omnigent.server.hot_read_cache` and harness/negative caching."""

from __future__ import annotations

import asyncio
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

    # Refresh extended expiry past original 12.0 deadline to 13.0.
    now += 1.5
    assert cache.get("a") == (True, {"k": "2"})

    # Expired entry is evicted rather than updated.
    now += 1.0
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
