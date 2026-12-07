"""Unit tests for :mod:`omnigent.server.session_updates_hub`."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from omnigent.server.session_updates_hub import SessionUpdatesHub, serialize_ws_frame


@pytest.mark.asyncio
async def test_hub_coalesces_concurrent_and_windowed_tabs() -> None:
    now = 100.0
    fetch_calls: list[list[str]] = []
    payload_version = 1

    async def fetcher(ids: list[str]) -> list[dict[str, Any]]:
        fetch_calls.append(list(ids))
        await asyncio.sleep(0.01)
        return [{"id": cid, "status": "idle", "ver": payload_version} for cid in ids]

    hub = SessionUpdatesHub(clock=lambda: now)

    # Five tabs tick simultaneously for the same watch-set -> single fetch.
    results = await asyncio.gather(
        *(
            hub.get_watched_rows(
                workspace_id="ws-1",
                user_id="user-1",
                watched_ids=["s1", "s2"],
                poll_interval_s=2.0,
                fetcher=fetcher,
                fresh=False,
            )
            for _ in range(5)
        )
    )
    assert len(fetch_calls) == 1
    first_revs = {cid: row.revision for cid, row in results[0].items()}
    for res in results[1:]:
        assert {cid: row.revision for cid, row in res.items()} == first_revs

    # Still within the coalescing window (effective_window = 1.0s) -> 0 new fetches.
    now += 0.5
    warm = await hub.get_watched_rows(
        workspace_id="ws-1",
        user_id="user-1",
        watched_ids=["s1", "s2"],
        poll_interval_s=2.0,
        fetcher=fetcher,
        fresh=False,
    )
    assert len(fetch_calls) == 1
    assert warm["s1"].revision == first_revs["s1"]

    # After window expires with UNCHANGED payload -> fetches once, revision stays stable.
    now += 1.0
    refreshed = await hub.get_watched_rows(
        workspace_id="ws-1",
        user_id="user-1",
        watched_ids=["s1", "s2"],
        poll_interval_s=2.0,
        fetcher=fetcher,
        fresh=False,
    )
    assert len(fetch_calls) == 2
    assert refreshed["s1"].revision == first_revs["s1"]

    # Mutate payload + advance clock -> revision bumps.
    payload_version = 2
    now += 1.5
    changed = await hub.get_watched_rows(
        workspace_id="ws-1",
        user_id="user-1",
        watched_ids=["s1", "s2"],
        poll_interval_s=2.0,
        fetcher=fetcher,
        fresh=False,
    )
    assert len(fetch_calls) == 3
    assert changed["s1"].revision > first_revs["s1"]
    assert changed["s1"].dump is not None
    assert changed["s1"].dump["ver"] == 2


@pytest.mark.asyncio
async def test_hub_invalidation_fresh_and_workspace_isolation() -> None:
    now = 200.0
    fetch_calls: list[tuple[str, list[str]]] = []

    def make_fetcher(tag: str):
        async def _fetch(ids: list[str]) -> list[dict[str, Any]]:
            fetch_calls.append((tag, list(ids)))
            return [{"id": cid, "tag": tag} for cid in ids]

        return _fetch

    hub = SessionUpdatesHub(clock=lambda: now)

    r_ws1 = await hub.get_watched_rows(
        workspace_id="ws-1",
        user_id="u1",
        watched_ids=["s1"],
        poll_interval_s=2.0,
        fetcher=make_fetcher("ws1"),
    )
    r_ws2 = await hub.get_watched_rows(
        workspace_id="ws-2",
        user_id="u1",
        watched_ids=["s1"],
        poll_interval_s=2.0,
        fetcher=make_fetcher("ws2"),
    )
    assert r_ws1["s1"].dump == {"id": "s1", "tag": "ws1"}
    assert r_ws2["s1"].dump == {"id": "s1", "tag": "ws2"}
    assert len(fetch_calls) == 2

    # Invalidating ws-1 session does not expire ws-2.
    hub.invalidate_session("ws-1", "s1")
    await hub.get_watched_rows(
        workspace_id="ws-2",
        user_id="u1",
        watched_ids=["s1"],
        poll_interval_s=2.0,
        fetcher=make_fetcher("ws2"),
    )
    assert len(fetch_calls) == 2
    await hub.get_watched_rows(
        workspace_id="ws-1",
        user_id="u1",
        watched_ids=["s1"],
        poll_interval_s=2.0,
        fetcher=make_fetcher("ws1"),
    )
    assert len(fetch_calls) == 3

    # fresh=True bypasses the coalescing window.
    await hub.get_watched_rows(
        workspace_id="ws-1",
        user_id="u1",
        watched_ids=["s1"],
        poll_interval_s=2.0,
        fetcher=make_fetcher("ws1"),
        fresh=True,
    )
    assert len(fetch_calls) == 4


def test_serialize_ws_frame_matches_json_semantics() -> None:
    frame = {
        "type": "changed",
        "items": [{"id": "s1", "input_tokens": None, "status": "idle", "labels": {"a": "b"}}],
    }
    encoded = serialize_ws_frame(frame)
    assert json.loads(encoded) == frame


@pytest.mark.asyncio
async def test_hub_snapshot_generation_reuse_leader_coalescing_and_frame_cache() -> None:
    now = 300.0
    fetch_calls: list[list[str]] = []
    version = 1

    async def fetcher(ids: list[str]) -> list[dict[str, Any]]:
        fetch_calls.append(list(ids))
        await asyncio.sleep(0.01)
        return [{"id": cid, "ver": version} for cid in ids]

    hub = SessionUpdatesHub(clock=lambda: now)

    # 10 simultaneous reconnect snapshots with the same state_generation -> 1 fetch!
    wave = await asyncio.gather(
        *(
            hub.get_watched_rows(
                workspace_id="ws-1",
                user_id="u1",
                watched_ids=["s1", "s2"],
                poll_interval_s=4.0,
                fetcher=fetcher,
                fresh=True,
                state_generation=(1, 1),
            )
            for _ in range(10)
        )
    )
    assert len(fetch_calls) == 1
    text1, rev1 = hub.serialize_snapshot_cached(
        workspace_id="ws-1", user_id="u1", watched_ids=["s1", "s2"], rows=wave[0]
    )
    text2, rev2 = hub.serialize_snapshot_cached(
        workspace_id="ws-1", user_id="u1", watched_ids=["s1", "s2"], rows=wave[1]
    )
    assert text1 is text2
    assert rev1 == rev2

    # Generation bump immediately forces fresh fetch on next snapshot.
    version = 2
    refreshed = await hub.get_watched_rows(
        workspace_id="ws-1",
        user_id="u1",
        watched_ids=["s1", "s2"],
        poll_interval_s=4.0,
        fetcher=fetcher,
        fresh=True,
        state_generation=(1, 2),
    )
    assert len(fetch_calls) == 2
    assert refreshed["s1"].dump == {"id": "s1", "ver": 2}

    # Concurrent fresh=True WITHOUT state_generation still coalesces waiting followers.
    await asyncio.gather(
        *(
            hub.get_watched_rows(
                workspace_id="ws-1",
                user_id="u1",
                watched_ids=["s1", "s2"],
                poll_interval_s=4.0,
                fetcher=fetcher,
                fresh=True,
                state_generation=None,
            )
            for _ in range(5)
        )
    )
    assert len(fetch_calls) == 3
