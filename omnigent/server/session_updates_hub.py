"""Coalesced per-user fanout hub for ``WS /v1/sessions/updates``.

Replaces N independent per-tab database polls with a shared per-``(workspace,
user)`` coalesced cache + single-flight loader:

- Concurrent tabs watching overlapping session sets share one store fetch per
  coalescing window instead of triggering N redundant DB/ORM/Pydantic passes.
- Concurrent ``fresh=True`` snapshot waves (e.g. 200 tabs reconnecting at once)
  either reuse a same-generation snapshot or coalesce behind one leader fetch.
- Each cached row carries a monotonic integer ``revision`` that bumps only when
  the serialized payload actually changes, turning per-tab delta detection from
  an O(fields) deep dict comparison into an O(1) integer comparison.
- Outgoing frames serialize with Rust ``pydantic_core.to_json`` and identical
  snapshot frames reuse their pre-serialized text across tabs.
"""

from __future__ import annotations

import asyncio
import collections
import time
from collections.abc import Awaitable, Callable, Hashable
from dataclasses import dataclass
from typing import Any

import pydantic_core

from omnigent.db.change_tracking import changed_since, settled_sequence
from omnigent.server.auth import admin_view_enabled
from omnigent.server.hot_read_cache import (
    get_conv_live_state_generation,
    get_global_live_state_generation,
    get_live_state_generation,
    hot_read_cache_ttl_s,
)

_MAX_COALESCE_WINDOW_S = 1.5
_MAX_CACHED_ROWS_PER_USER = 2048
_MAX_TRACKED_USERS = 1024
# How long an unchanged row is kept before it is read again anyway. It bounds what
# the change tracking cannot see: writes by another server process.
_MAX_ROW_AGE_S = 30.0


def serialize_ws_frame(frame: dict[str, Any]) -> str:
    """Serialize a WebSocket JSON text frame in Rust via ``pydantic_core``."""
    return pydantic_core.to_json(frame).decode("utf-8")


@dataclass(frozen=True, slots=True)
class RowDeps:
    """What a built row shows beyond its own session."""

    session_ids: tuple[str, ...] = ()
    family: bool = False
    # The volatile state the row was built with.
    volatile: Hashable = None


@dataclass(frozen=True, slots=True)
class IncrementalSource:
    """Reads that let the hub re-fetch only the rows that changed.

    :param fetch: Build rows for ids, with what each row depends on.
    :param volatile: Per-id state that changes without a write, such as liveness.
        It is read only for rows already cached.
    """

    fetch: Callable[[list[str]], Awaitable[tuple[list[dict[str, Any]], dict[str, RowDeps]]]]
    volatile: Callable[[list[str]], Awaitable[dict[str, Hashable]]]
    max_row_age_s: float = _MAX_ROW_AGE_S


@dataclass(slots=True)
class CachedWatchedRow:
    """One cached watched-session projection with a change-detection revision."""

    fetched_at: float
    revision: int
    dump: dict[str, Any] | None  # None = absent or inaccessible
    generation: Any | None = None
    fetch_seq: int = 0
    # Change sequences sampled before the read, for incremental invalidation.
    db_seen: int = 0
    live_seen: int = 0
    deps: RowDeps = RowDeps()

    def is_stale(self, session_id: str, volatile: Hashable) -> bool:
        """Whether anything this row was built from changed since it was read."""
        if get_global_live_state_generation() > self.live_seen:
            return True
        # An absent or inaccessible row shows nothing volatile.
        if self.dump is not None and volatile != self.deps.volatile:
            return True
        session_ids = (session_id, *self.deps.session_ids)
        if any(get_conv_live_state_generation(sid) > self.live_seen for sid in session_ids):
            return True
        return changed_since(self.db_seen, session_ids, family=self.deps.family)


class _UserWatchState:
    __slots__ = (
        "fetch_seq",
        "last_snapshot_key",
        "last_snapshot_text",
        "lock",
        "next_revision",
        "rows",
    )

    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.rows: dict[str, CachedWatchedRow] = {}
        self.next_revision = 1
        self.fetch_seq = 0
        self.last_snapshot_key: tuple[tuple[str, ...], tuple[int, ...]] | None = None
        self.last_snapshot_text: str | None = None


class SessionUpdatesHub:
    """Per-app coalesced watch-set cache shared across all ``/sessions/updates`` sockets."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        max_window_s: float = _MAX_COALESCE_WINDOW_S,
        max_users: int = _MAX_TRACKED_USERS,
    ) -> None:
        self._clock = clock
        self._max_window_s = max_window_s
        self._max_users = max_users
        # Keyed by (workspace_id, user_id, admin_view).
        self._users: collections.OrderedDict[
            tuple[int | str, str | None, bool], _UserWatchState
        ] = collections.OrderedDict()

    def _state_for(
        self, workspace_id: int | str, user_id: str | None, *, admin_view: bool | None = None
    ) -> _UserWatchState:
        effective_admin_view = admin_view_enabled() if admin_view is None else admin_view
        key = (workspace_id, user_id, effective_admin_view)
        state = self._users.get(key)
        if state is None:
            state = _UserWatchState()
            self._users[key] = state
            if self._max_users > 0:
                while len(self._users) > self._max_users:
                    self._users.popitem(last=False)
        else:
            self._users.move_to_end(key)
        return state

    def effective_window_s(self, poll_interval_s: float) -> float:
        """Bound the coalescing window to half the poll interval and the cache TTL."""
        cache_ttl = hot_read_cache_ttl_s()
        if cache_ttl <= 0.0 or poll_interval_s <= 0.0:
            return 0.0
        return min(poll_interval_s * 0.5, self._max_window_s, cache_ttl)

    @staticmethod
    def _row_is_reusable(
        cached: CachedWatchedRow | None,
        *,
        now: float,
        window_s: float,
        require_generation: Any | None,
    ) -> bool:
        if cached is None or window_s <= 0.0:
            return False
        if (now - cached.fetched_at) >= window_s:
            return False
        if require_generation is not None and cached.generation != require_generation:
            return False
        return True

    async def get_watched_rows(
        self,
        *,
        workspace_id: int | str,
        user_id: str | None,
        watched_ids: list[str],
        poll_interval_s: float,
        fetcher: Callable[[list[str]], Awaitable[list[dict[str, Any]]]],
        fresh: bool = False,
        state_generation: Any | None = None,
        admin_view: bool | None = None,
        incremental: IncrementalSource | None = None,
    ) -> dict[str, CachedWatchedRow]:
        """Return ``session_id -> CachedWatchedRow`` for *watched_ids*, coalescing fetches.

        - When ``fresh=False``, entries younger than :meth:`effective_window_s`
          (and matching *state_generation* if supplied) are served from memory.
        - When ``fresh=True`` and *state_generation* is supplied, entries whose
          stored generation still equals *state_generation* within the cache
          window are reused without re-querying SQL — eliminating reconnect
          thundering herds while staying immediately fresh after any mutation.
        - When ``fresh=True`` without a matching generation, concurrent callers
          still serialize cleanly and any follower whose arrival preceded a
          just-completed fetch reuses it.

        With *incremental* (and caching enabled), *fetcher* and *state_generation*
        are not used: a cached row is served until a write or a volatile change
        touches it, or until it is ``max_row_age_s`` old.
        """
        if not watched_ids:
            return {}

        base_window_s = self.effective_window_s(poll_interval_s)
        if incremental is not None and base_window_s > 0.0:
            state = self._state_for(workspace_id, user_id, admin_view=admin_view)
            return await self._get_changed_rows(state, watched_ids, incremental)
        # Periodic ticker polls (fresh=False) intentionally coalesce across the
        # full window even while background PATCH/usage traffic writes labels;
        # initial watch snapshots (fresh=True) require an exact generation match.
        if fresh:
            window_s = min(base_window_s, 1.0) if state_generation is not None else 0.0
            require_gen = state_generation
        else:
            window_s = base_window_s
            require_gen = None

        state = self._state_for(workspace_id, user_id, admin_view=admin_view)

        # Lock-free fast check when every watched id is still valid.
        if window_s > 0.0:
            now = self._clock()
            fast_result: dict[str, CachedWatchedRow] = {}
            all_valid = True
            for cid in watched_ids:
                cached = state.rows.get(cid)
                if not self._row_is_reusable(
                    cached, now=now, window_s=window_s, require_generation=require_gen
                ):
                    all_valid = False
                    break
                assert cached is not None
                fast_result[cid] = cached
            if all_valid:
                return fast_result

        seq_before_lock = state.fetch_seq
        async with state.lock:
            now = self._clock()
            missing: list[str] = []
            if window_s <= 0.0:
                # Even on fresh=True without a generation token, if another
                # coroutine fetched this id while we queued on state.lock, its
                # snapshot is linearizable for our request.
                for cid in watched_ids:
                    cached = state.rows.get(cid)
                    if cached is None or cached.fetch_seq <= seq_before_lock:
                        missing.append(cid)
            else:
                for cid in watched_ids:
                    cached = state.rows.get(cid)
                    if not self._row_is_reusable(
                        cached, now=now, window_s=window_s, require_generation=require_gen
                    ):
                        missing.append(cid)

            if missing:
                fetched_items = await fetcher(missing)
                self._store_rows(state, watched_ids, missing, fetched_items, state_generation)

            return {cid: state.rows[cid] for cid in watched_ids if cid in state.rows}

    async def _get_changed_rows(
        self, state: _UserWatchState, watched_ids: list[str], source: IncrementalSource
    ) -> dict[str, CachedWatchedRow]:
        async with state.lock:
            # Sampled before every read, so a write that lands during one is seen
            # by the next call.
            db_seen = settled_sequence(hot_read_cache_ttl_s())
            live_seen = get_live_state_generation()
            cached = [
                cid
                for cid in watched_ids
                if (row := state.rows.get(cid)) is not None and row.dump is not None
            ]
            volatile = await source.volatile(cached) if cached else {}
            now = self._clock()
            missing = [
                cid
                for cid in watched_ids
                if (row := state.rows.get(cid)) is None
                or row.fetched_at == 0.0
                or now - row.fetched_at >= source.max_row_age_s
                or row.is_stale(cid, volatile.get(cid))
            ]
            if missing:
                items, deps = await source.fetch(missing)
                self._store_rows(state, watched_ids, missing, items, None)
                for cid in missing:
                    row = state.rows[cid]
                    row.db_seen = db_seen
                    row.live_seen = live_seen
                    row.deps = deps.get(cid, RowDeps())
            return {cid: state.rows[cid] for cid in watched_ids if cid in state.rows}

    def _store_rows(
        self,
        state: _UserWatchState,
        watched_ids: list[str],
        fetched_ids: list[str],
        items: list[dict[str, Any]],
        state_generation: Any | None,
    ) -> None:
        fetched_by_id = {item["id"]: item for item in items}
        fetched_at = self._clock()
        state.fetch_seq += 1
        current_seq = state.fetch_seq
        for cid in fetched_ids:
            new_dump = fetched_by_id.get(cid)
            prev = state.rows.get(cid)
            if prev is not None and prev.dump == new_dump:
                # Content unchanged: refresh timestamp without bumping revision
                # so every watching tab skips this row in O(1).
                prev.fetched_at = fetched_at
                prev.generation = state_generation
                prev.fetch_seq = current_seq
            else:
                rev = state.next_revision
                state.next_revision = rev + 1
                state.rows[cid] = CachedWatchedRow(
                    fetched_at=fetched_at,
                    revision=rev,
                    dump=new_dump,
                    generation=state_generation,
                    fetch_seq=current_seq,
                )
        # Keep per-user cache bounded if watch sets churn heavily.
        if len(state.rows) > _MAX_CACHED_ROWS_PER_USER:
            watched_set = set(watched_ids)
            evictable = [key for key in state.rows if key not in watched_set]
            overflow = len(state.rows) - _MAX_CACHED_ROWS_PER_USER
            oldest_keys = sorted(evictable, key=lambda key: state.rows[key].fetched_at)[:overflow]
            for key in oldest_keys:
                state.rows.pop(key, None)

    def serialize_snapshot_cached(
        self,
        *,
        workspace_id: int | str,
        user_id: str | None,
        watched_ids: list[str],
        rows: dict[str, CachedWatchedRow],
        admin_view: bool | None = None,
    ) -> tuple[str, dict[str, int]]:
        """Serialize a snapshot frame, reusing cached JSON text when revisions match."""
        state = self._state_for(workspace_id, user_id, admin_view=admin_view)
        revs: list[int] = []
        ids_included: list[str] = []
        last_sent: dict[str, int] = {}
        for cid in watched_ids:
            row = rows.get(cid)
            if row is not None and row.dump is not None:
                ids_included.append(cid)
                revs.append(row.revision)
                last_sent[cid] = row.revision
        cache_key = (tuple(ids_included), tuple(revs))
        if state.last_snapshot_key == cache_key and state.last_snapshot_text is not None:
            return state.last_snapshot_text, last_sent
        snapshot_items = [rows[cid].dump for cid in ids_included]
        text = serialize_ws_frame({"type": "snapshot", "items": snapshot_items})
        state.last_snapshot_key = cache_key
        state.last_snapshot_text = text
        return text, last_sent

    def invalidate_session(self, workspace_id: int | str, session_id: str) -> None:
        """Force the next tick for any user watching *session_id* to re-read it."""
        for (ws, _, _), state in self._users.items():
            if ws != workspace_id:
                continue
            cached = state.rows.get(session_id)
            if cached is not None:
                # Zeroing fetched_at expires the entry while keeping its previous
                # dump+revision so an unchanged re-read still avoids spurious frames.
                cached.fetched_at = 0.0
                cached.generation = None

    def invalidate_user(self, workspace_id: int | str, user_id: str | None) -> None:
        """Expire all cached rows for one ``(workspace_id, user_id)`` across admin-view modes."""
        for admin_view in (False, True):
            state = self._users.get((workspace_id, user_id, admin_view))
            if state is None:
                continue
            for cached in state.rows.values():
                cached.fetched_at = 0.0
                cached.generation = None
            state.last_snapshot_key = None
            state.last_snapshot_text = None
