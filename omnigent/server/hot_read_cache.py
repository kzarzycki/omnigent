"""In-memory hot-read projection caches with write-through invalidation.

All caches in this module are:

- **Store-instance scoped** — no module-level singletons that leak across tests.
- **Workspace scoped** — keys include ``workspace_id`` so multi-tenant slices
  stay isolated.
- **Bounded LRU + short TTL** — prevents unbounded memory growth and bounds
  cross-replica staleness (configured via ``OMNIGENT_HOT_READ_CACHE_TTL_S``,
  default ``2.0`` s; ``0`` disables caching).
- **Generation guarded** — every invalidation bumps a monotonic generation so
  an in-flight DB read that started before a write cannot re-populate stale
  state after the write invalidated it.
"""

from __future__ import annotations

import asyncio
import collections
import os
import threading
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from omnigent.stores.conversation_store import SpawnTreeUsage

_HOT_READ_CACHE_TTL_ENV = "OMNIGENT_HOT_READ_CACHE_TTL_S"
_DEFAULT_HOT_READ_CACHE_TTL_S = 2.0

_SUMMABLE_USAGE_KEYS = (
    "input_tokens",
    "output_tokens",
    "total_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
    "total_cost_usd",
)


_LIVE_STATE_GEN_LOCK = threading.Lock()
_LIVE_STATE_GENERATION = 0
_LIVE_STATE_GLOBAL_GENERATION = 0
# Bounded per-(workspace, conversation_id) live-state watermarks.
# custom-lint: disable-next=workspace-scoped-cache -- keyed explicitly by (workspace_id, conv_id)
_LIVE_STATE_CONV_GENERATIONS: dict[tuple[int, str], int] = {}
_LIVE_STATE_CONV_MAX = 8192


def bump_live_state_generation(conversation_id: str | None = None) -> int:
    """Increment the monotonic counter for in-memory live session state changes.

    When *conversation_id* is given, records a per-conversation watermark so
    page caches only re-render that single row; otherwise advances the global
    live-state watermark as well.
    """
    global _LIVE_STATE_GENERATION, _LIVE_STATE_GLOBAL_GENERATION
    from omnigent.db.db_models import current_workspace_id

    with _LIVE_STATE_GEN_LOCK:
        _LIVE_STATE_GENERATION += 1
        seq = _LIVE_STATE_GENERATION
        if isinstance(conversation_id, str) and conversation_id:
            if len(_LIVE_STATE_CONV_GENERATIONS) >= _LIVE_STATE_CONV_MAX:
                _LIVE_STATE_CONV_GENERATIONS.clear()
                _LIVE_STATE_GLOBAL_GENERATION = seq
            _LIVE_STATE_CONV_GENERATIONS[(current_workspace_id(), conversation_id)] = seq
        else:
            _LIVE_STATE_GLOBAL_GENERATION = seq
        return seq


def get_live_state_generation() -> int:
    """Return the current monotonic counter for in-memory live session state."""
    return _LIVE_STATE_GENERATION


def get_global_live_state_generation() -> int:
    """Return the monotonic watermark for process/workspace-wide live state changes."""
    return _LIVE_STATE_GLOBAL_GENERATION


def get_conv_live_state_generation(conversation_id: str) -> int:
    """Return the latest live-state watermark for *conversation_id* in this workspace."""
    from omnigent.db.db_models import current_workspace_id

    with _LIVE_STATE_GEN_LOCK:
        return _LIVE_STATE_CONV_GENERATIONS.get((current_workspace_id(), conversation_id), 0)


def hot_read_cache_ttl_s() -> float:
    """Return the hot-read cache TTL in seconds (``<= 0`` disables caching)."""
    raw = os.environ.get(_HOT_READ_CACHE_TTL_ENV)
    if raw is None:
        return _DEFAULT_HOT_READ_CACHE_TTL_S
    try:
        return max(float(raw), 0.0)
    except ValueError:
        return _DEFAULT_HOT_READ_CACHE_TTL_S


@dataclass(frozen=True, slots=True)
class FamilyMemberSummary:
    """Lightweight family-member projection for ``project_families``.

    Carries only the five columns needed to choose a family representative and
    build :class:`SessionFamily` metadata without hydrating ORM entities,
    conversation labels, or compressed metadata blobs.
    """

    id: str
    family_id: str
    title: str | None
    archived: bool
    created_at: int
    project_id: str | None = None
    labels: Mapping[str, str] = field(default_factory=dict)


class TtlLruCache[K, V]:
    """Thread-safe, generation-guarded, bounded LRU cache with monotonic TTL."""

    def __init__(
        self,
        *,
        max_entries: int = 2048,
        ttl_s: float | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._max_entries = max_entries
        self._ttl_s = hot_read_cache_ttl_s() if ttl_s is None else max(ttl_s, 0.0)
        self._clock = clock
        self._lock = threading.Lock()
        self._entries: collections.OrderedDict[K, tuple[float, V]] = collections.OrderedDict()
        self._generation = 0

    @property
    def ttl_s(self) -> float:
        return self._ttl_s

    @property
    def enabled(self) -> bool:
        return self._ttl_s > 0.0

    def generation(self) -> int:
        """Sample the current invalidation generation before starting a DB read."""
        with self._lock:
            return self._generation

    def get(self, key: K) -> tuple[bool, V | None]:
        """Return ``(hit, value)`` for *key*, expiring stale entries lazily."""
        if self._ttl_s <= 0.0:
            return False, None
        now = self._clock()
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return False, None
            expiry, value = entry
            if now >= expiry:
                del self._entries[key]
                return False, None
            self._entries.move_to_end(key)
            return True, value

    def get_many(self, keys: Sequence[K]) -> tuple[dict[K, V], list[K]]:
        """Return ``(hits, misses)`` for a batch of keys in one lock acquisition."""
        if self._ttl_s <= 0.0 or not keys:
            return {}, list(keys)
        now = self._clock()
        hits: dict[K, V] = {}
        misses: list[K] = []
        with self._lock:
            for key in keys:
                entry = self._entries.get(key)
                if entry is None:
                    misses.append(key)
                    continue
                expiry, value = entry
                if now >= expiry:
                    del self._entries[key]
                    misses.append(key)
                    continue
                self._entries.move_to_end(key)
                hits[key] = value
        return hits, misses

    def min_remaining_ttl_s(self, keys: Sequence[K]) -> float | None:
        """Return the smallest remaining TTL across *keys*, or ``None`` if any misses."""
        if self._ttl_s <= 0.0 or not keys:
            return None
        now = self._clock()
        min_rem: float | None = None
        with self._lock:
            for key in keys:
                entry = self._entries.get(key)
                if entry is None:
                    return None
                rem = entry[0] - now
                if rem <= 0.0:
                    return None
                if min_rem is None or rem < min_rem:
                    min_rem = rem
        return min_rem

    def put(self, key: K, value: V, *, generation: int | None = None) -> None:
        """Store *value* under *key* unless a newer invalidation superseded *generation*."""
        if self._ttl_s <= 0.0:
            return
        expiry = self._clock() + self._ttl_s
        with self._lock:
            if generation is not None and generation != self._generation:
                return
            self._entries[key] = (expiry, value)
            self._entries.move_to_end(key)
            if self._max_entries > 0:
                while len(self._entries) > self._max_entries:
                    self._entries.popitem(last=False)

    def put_many(self, items: dict[K, V], *, generation: int | None = None) -> None:
        """Store multiple entries under one lock acquisition."""
        if self._ttl_s <= 0.0 or not items:
            return
        expiry = self._clock() + self._ttl_s
        with self._lock:
            if generation is not None and generation != self._generation:
                return
            for key, value in items.items():
                self._entries[key] = (expiry, value)
                self._entries.move_to_end(key)
            if self._max_entries > 0:
                while len(self._entries) > self._max_entries:
                    self._entries.popitem(last=False)

    def update_if_present(self, key: K, updater: Callable[[V], V]) -> bool:
        """Atomically replace a live entry's value in-place without evicting it."""
        now = self._clock()
        with self._lock:
            self._generation += 1
            if self._ttl_s <= 0.0:
                self._entries.pop(key, None)
                return False
            entry = self._entries.get(key)
            if entry is None:
                return False
            expiry, value = entry
            if now >= expiry:
                del self._entries[key]
                return False
            # Preserve original expiry so repeated write-through updates cannot
            # postpone multi-replica convergence beyond the configured TTL.
            self._entries[key] = (expiry, updater(value))
            self._entries.move_to_end(key)
            return True

    def invalidate(self, key: K) -> None:
        """Evict *key* and bump the invalidation generation."""
        with self._lock:
            self._generation += 1
            self._entries.pop(key, None)

    def invalidate_where(self, predicate: Callable[[K], bool]) -> None:
        """Evict every key matching *predicate* and bump the generation."""
        with self._lock:
            self._generation += 1
            stale = [key for key in self._entries if predicate(key)]
            for key in stale:
                del self._entries[key]

    def clear(self) -> None:
        """Evict every cached entry and bump the generation."""
        with self._lock:
            self._generation += 1
            self._entries.clear()


def _copy_usage_dict(usage: dict[str, Any]) -> dict[str, Any]:
    """Return a defensive copy of a summed usage dict (including nested ``by_model``)."""
    copied = dict(usage)
    by_model = copied.get("by_model")
    if isinstance(by_model, dict):
        copied["by_model"] = {
            model: dict(bucket) if isinstance(bucket, dict) else bucket
            for model, bucket in by_model.items()
        }
    return copied


def _compute_subtree_sum(
    nodes: dict[str, SpawnTreeUsage],
    children: dict[str | None, list[str]],
    root_node_id: str,
) -> dict[str, Any]:
    """Sum usage across *root_node_id* and all descendants using pre-indexed adjacency."""
    if root_node_id not in nodes:
        return {}
    totals: dict[str, Any] = {}
    by_model_totals: dict[str, dict[str, float]] = {}
    policy_cost_total = 0.0
    any_policy_cost = False

    stack = [root_node_id]
    visited: set[str] = set()
    while stack:
        cid = stack.pop()
        if cid in visited:
            continue
        visited.add(cid)
        node = nodes.get(cid)
        if node is None:
            continue
        session_usage = node.session_usage
        if session_usage:
            for key in _SUMMABLE_USAGE_KEYS:
                value = session_usage.get(key)
                if value is not None:
                    totals[key] = totals.get(key, 0.0) + value
            per_conv_by_model = session_usage.get("by_model")
            if isinstance(per_conv_by_model, dict):
                for model, bucket in per_conv_by_model.items():
                    if not isinstance(bucket, dict):
                        continue
                    agg_bucket = by_model_totals.setdefault(model, {})
                    for key, value in bucket.items():
                        if isinstance(value, (int, float)) and not isinstance(value, bool):
                            agg_bucket[key] = agg_bucket.get(key, 0.0) + value
            per_conv_policy_cost = session_usage.get("policy_cost_usd")
            if per_conv_policy_cost is None:
                per_conv_policy_cost = session_usage.get("total_cost_usd")
            if per_conv_policy_cost is not None:
                policy_cost_total += per_conv_policy_cost
                any_policy_cost = True
        child_list = children.get(cid)
        if child_list:
            stack.extend(child_list)

    if any_policy_cost:
        totals["policy_cost_usd"] = policy_cost_total
    if by_model_totals:
        totals["by_model"] = by_model_totals
    return totals


@dataclass(slots=True)
class _CachedUsageTree:
    expiry: float
    nodes: dict[str, SpawnTreeUsage]
    children: dict[str | None, list[str]]
    rows_snapshot: tuple[SpawnTreeUsage, ...]
    subtree_sums: dict[str, dict[str, Any]]


class SpawnTreeUsageCache:
    """In-memory spawn-tree usage projection with O(1) incremental node updates.

    Eliminates repeated 180-row SQL scans, zstd decompressions, JSON decodes,
    and Python ``by_model`` merges across ``GET /v1/sessions/{id}``,
    ``PATCH /v1/sessions/{id}``, and ``POST /v1/sessions/{id}/events``
    (``external_session_usage``).
    """

    def __init__(
        self,
        *,
        max_trees: int = 512,
        ttl_s: float | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._max_trees = max_trees
        self._ttl_s = hot_read_cache_ttl_s() if ttl_s is None else max(ttl_s, 0.0)
        self._clock = clock
        self._lock = threading.Lock()
        self._trees: collections.OrderedDict[tuple[int | str, str], _CachedUsageTree] = (
            collections.OrderedDict()
        )
        # Reverse index: (workspace_id, conv_id) -> root_id for O(1) incremental updates
        # when a caller writes usage without already knowing root_conversation_id.
        self._conv_to_root: dict[tuple[int | str, str], str] = {}
        self._generation = 0

    @property
    def enabled(self) -> bool:
        return self._ttl_s > 0.0

    def generation(self) -> int:
        with self._lock:
            return self._generation

    def _evict_key_locked(self, key: tuple[int | str, str]) -> None:
        removed = self._trees.pop(key, None)
        if removed is not None:
            ws = key[0]
            for cid in removed.nodes:
                if self._conv_to_root.get((ws, cid)) == key[1]:
                    del self._conv_to_root[(ws, cid)]

    def _get_live_locked(
        self, workspace_id: int | str, root_id: str, now: float
    ) -> _CachedUsageTree | None:
        key = (workspace_id, root_id)
        entry = self._trees.get(key)
        if entry is None:
            return None
        if now >= entry.expiry:
            self._evict_key_locked(key)
            return None
        self._trees.move_to_end(key)
        return entry

    def get_tree(self, workspace_id: int | str, root_id: str) -> tuple[SpawnTreeUsage, ...] | None:
        """Return the cached tree rows for ``(workspace_id, root_id)``, or ``None``."""
        if self._ttl_s <= 0.0:
            return None
        now = self._clock()
        with self._lock:
            entry = self._get_live_locked(workspace_id, root_id, now)
            return entry.rows_snapshot if entry is not None else None

    def remaining_ttl_s(self, workspace_id: int | str, root_id: str) -> float | None:
        """Return seconds remaining before ``(workspace_id, root_id)`` expires, or ``None``."""
        if self._ttl_s <= 0.0:
            return None
        now = self._clock()
        with self._lock:
            entry = self._trees.get((workspace_id, root_id))
            if entry is None or now >= entry.expiry:
                return None
            return entry.expiry - now

    def get_subtree_usage(
        self, workspace_id: int | str, root_id: str, conv_id: str
    ) -> tuple[bool, dict[str, Any], tuple[SpawnTreeUsage, ...] | None]:
        """Return ``(hit, subtree_usage_copy, tree_rows)`` for *conv_id* under *root_id*."""
        if self._ttl_s <= 0.0:
            return False, {}, None
        now = self._clock()
        with self._lock:
            entry = self._get_live_locked(workspace_id, root_id, now)
            if entry is None or conv_id not in entry.nodes:
                return False, {}, None
            cached_sum = entry.subtree_sums.get(conv_id)
            if cached_sum is None:
                cached_sum = _compute_subtree_sum(entry.nodes, entry.children, conv_id)
                entry.subtree_sums[conv_id] = cached_sum
            return True, _copy_usage_dict(cached_sum), entry.rows_snapshot

    def put_tree(
        self,
        workspace_id: int | str,
        root_id: str,
        rows: Sequence[SpawnTreeUsage],
        *,
        generation: int | None = None,
    ) -> None:
        """Populate the cache with a freshly loaded spawn tree."""
        if self._ttl_s <= 0.0:
            return
        nodes: dict[str, SpawnTreeUsage] = {}
        children: dict[str | None, list[str]] = {}
        for row in rows:
            nodes[row.id] = row
            children.setdefault(row.parent_conversation_id, []).append(row.id)
        rows_tuple = tuple(rows)
        expiry = self._clock() + self._ttl_s
        key = (workspace_id, root_id)
        with self._lock:
            if generation is not None and generation != self._generation:
                return
            self._evict_key_locked(key)
            self._trees[key] = _CachedUsageTree(
                expiry=expiry,
                nodes=nodes,
                children=children,
                rows_snapshot=rows_tuple,
                subtree_sums={},
            )
            for cid in nodes:
                self._conv_to_root[(workspace_id, cid)] = root_id
            if self._max_trees > 0:
                while len(self._trees) > self._max_trees:
                    oldest_key, oldest_entry = self._trees.popitem(last=False)
                    ws, old_root = oldest_key
                    for cid in oldest_entry.nodes:
                        if self._conv_to_root.get((ws, cid)) == old_root:
                            del self._conv_to_root[(ws, cid)]

    def update_node_usage(
        self,
        workspace_id: int | str,
        conv_id: str,
        new_usage: dict[str, Any],
        *,
        root_id: str | None = None,
    ) -> bool:
        """Incrementally update one node's usage in O(depth) without re-reading SQL."""
        now = self._clock()
        with self._lock:
            self._generation += 1
            if self._ttl_s <= 0.0:
                return False
            resolved_root = root_id or self._conv_to_root.get((workspace_id, conv_id))
            if resolved_root is None:
                return False
            entry = self._get_live_locked(workspace_id, resolved_root, now)
            if entry is None:
                return False
            old_node = entry.nodes.get(conv_id)
            if old_node is None:
                return False
            updated_node = replace(
                old_node,
                session_usage=_copy_usage_dict(new_usage),
            )
            entry.nodes[conv_id] = updated_node
            entry.rows_snapshot = tuple(entry.nodes.values())
            # Invalidate only the affected node + its ancestor chain in subtree_sums.
            cursor: str | None = conv_id
            seen: set[str] = set()
            while cursor is not None and cursor not in seen:
                seen.add(cursor)
                entry.subtree_sums.pop(cursor, None)
                node = entry.nodes.get(cursor)
                cursor = node.parent_conversation_id if node is not None else None
            # Preserve original tree expiry so continuous usage ticks still
            # converge with external-replica changes within the TTL.
            return True

    def invalidate_root(self, workspace_id: int | str, root_id: str) -> None:
        """Evict the cached tree for ``(workspace_id, root_id)``."""
        with self._lock:
            self._generation += 1
            self._evict_key_locked((workspace_id, root_id))

    def invalidate_conversation(self, workspace_id: int | str, conv_id: str) -> None:
        """Evict whichever cached tree contains *conv_id*."""
        with self._lock:
            self._generation += 1
            root_id = self._conv_to_root.get((workspace_id, conv_id))
            if root_id is not None:
                self._evict_key_locked((workspace_id, root_id))
            # Also handle the case where conv_id itself is the root key.
            self._evict_key_locked((workspace_id, conv_id))

    def clear(self) -> None:
        """Evict all cached spawn trees."""
        with self._lock:
            self._generation += 1
            self._trees.clear()
            self._conv_to_root.clear()


class AsyncResponseCache[K]:
    """Generation-guarded, single-flight async cache for pre-encoded response bytes.

    Concurrent misses for the same key share one detached loader task so
    cancelling one waiting request does not abort siblings. Cached entries are
    served only when the caller's ``generation`` token matches and TTL has not
    elapsed.

    A caller whose generation is newer than the running load cannot use its
    result, so it shares one queued load that starts when the running one ends,
    or after ``max_queue_wait_s`` when that one is stuck. Without the queue,
    every write during a load would let each waiting reader start its own copy
    of the same work.
    """

    def __init__(
        self,
        *,
        max_entries: int = 128,
        max_ttl_s: float = 1.5,
        max_queue_wait_s: float = 5.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._max_entries = max_entries
        self._max_ttl_s = max(max_ttl_s, 0.0)
        self._max_queue_wait_s = max_queue_wait_s
        self._clock = clock
        self._entries: collections.OrderedDict[K, tuple[float, Any, bytes]] = (
            collections.OrderedDict()
        )
        self._inflight: dict[K, tuple[Any, asyncio.Task[tuple[bytes, bool]]]] = {}
        # At most one load per key, not started yet: it waits for the running one.
        self._queued: dict[K, tuple[Any, asyncio.Task[tuple[bytes, bool]]]] = {}

    def _effective_ttl_s(self) -> float:
        ttl = hot_read_cache_ttl_s()
        if ttl <= 0.0 or self._max_ttl_s <= 0.0:
            return 0.0
        return min(ttl, self._max_ttl_s)

    async def get_or_load(
        self,
        key: K,
        *,
        generation: Any | None,
        loader: Callable[[], Awaitable[tuple[bytes, bool]]],
    ) -> bytes:
        """Return cached bytes or coalesce concurrent loads for *key*.

        *loader* returns ``(payload_bytes, cacheable)``. When *generation* is
        ``None`` or *cacheable* is ``False``, the result is not stored in the
        TTL cache, though concurrent in-flight callers for the same
        ``(key, generation)`` still coalesce.

        A result always comes from a load that started after the caller asked,
        or that started at the caller's own generation.
        """
        ttl_s = self._effective_ttl_s()
        now = self._clock()
        if generation is not None and ttl_s > 0.0:
            cached = self._entries.get(key)
            if cached is not None:
                expiry, cached_gen, payload = cached
                if now < expiry and cached_gen == generation:
                    self._entries.move_to_end(key)
                    return payload
                del self._entries[key]

        inflight = self._inflight.get(key)
        if inflight is not None and (generation is None or inflight[0] == generation):
            payload, _ = await asyncio.shield(inflight[1])
            return payload

        queued = self._queued.get(key)
        if queued is not None:
            # It has not started, so it will read everything up to now: the
            # result can be cached under this caller's newer generation.
            self._queued[key] = (generation, queued[1])
            payload, _ = await asyncio.shield(queued[1])
            return payload

        async def _run(previous: asyncio.Task[tuple[bytes, bool]] | None) -> tuple[bytes, bool]:
            load_generation = generation
            if previous is not None:
                await asyncio.wait({previous}, timeout=self._max_queue_wait_s)
                load_generation, _ = self._queued.pop(key)
                self._inflight[key] = (load_generation, task)
            try:
                payload, cacheable = await loader()
            finally:
                current = self._inflight.get(key)
                if current is not None and current[1] is task:
                    del self._inflight[key]
            if cacheable and load_generation is not None and ttl_s > 0.0:
                self._entries[key] = (self._clock() + ttl_s, load_generation, payload)
                self._entries.move_to_end(key)
                if self._max_entries > 0:
                    while len(self._entries) > self._max_entries:
                        self._entries.popitem(last=False)
            return payload, cacheable

        if inflight is not None:
            task = asyncio.create_task(_run(inflight[1]))
            self._queued[key] = (generation, task)
        else:
            task = asyncio.create_task(_run(None))
            self._inflight[key] = (generation, task)
        payload, _ = await asyncio.shield(task)
        return payload

    def clear(self) -> None:
        self._entries.clear()
