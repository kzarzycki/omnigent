"""Tests for Perf PR 5 (#2993 / #2951): compression reuse, SQL list fast paths, and PR refresh."""

from __future__ import annotations

import concurrent.futures
import copy
import json
import threading
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine, event, text
from zstandard import ZstdError

from omnigent.db import compression
from omnigent.db.utils import get_or_create_engine
from omnigent.server import session_pull_requests
from omnigent.server.session_pull_requests import PullRequestRefresher
from omnigent.stores import session_pull_request_store as pr_store_module
from omnigent.stores.conversation_store import SIDE_CHAT_LABEL_KEY
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.session_pull_request_store import (
    PullRequestReport,
    SessionPullRequestStore,
    UnreadablePullRequestsError,
    _decode,
    _fast_decode_document,
)
from tests._helpers.session import post_session_bundle
from tests.server.helpers import build_agent_bundle

OWNER = {"X-Forwarded-Email": "owner@example.test"}
PR_URL = "https://github.com/example/perf/pull/99"


@contextmanager
def capture_sql(engine: Engine) -> Iterator[list[str]]:
    statements: list[str] = []

    def _before_execute(
        _conn: object,
        _cursor: object,
        statement: str,
        _parameters: object,
        _context: object,
        _executemany: bool,
    ) -> None:
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", _before_execute)
    try:
        yield statements
    finally:
        event.remove(engine, "before_cursor_execute", _before_execute)


async def _create_session(
    client: httpx.AsyncClient,
    *,
    title: str,
    labels: dict[str, str] | None = None,
) -> str:
    metadata: dict[str, Any] = {"title": title}
    if labels:
        metadata["labels"] = labels
    response = await post_session_bundle(
        client.post,
        "/v1/sessions",
        build_agent_bundle(name="hello_world"),
        metadata=metadata,
        headers=OWNER,
    )
    assert response.status_code == 201, response.text
    return response.json()["session_id"]


def test_compression_reuses_thread_local_codecs_and_recovers_from_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Thread-local zstd codecs are reused across encode/decode calls and isolated per thread."""
    real_compressor = compression.zstandard.ZstdCompressor
    real_decompressor = compression.zstandard.ZstdDecompressor
    compressor_inits = 0
    unbounded_decompressor_inits = 0
    bounded_decompressor_inits = 0

    def _counting_compressor(*args: Any, **kwargs: Any) -> Any:
        nonlocal compressor_inits
        compressor_inits += 1
        return real_compressor(*args, **kwargs)

    def _counting_decompressor(*args: Any, **kwargs: Any) -> Any:
        nonlocal unbounded_decompressor_inits, bounded_decompressor_inits
        if kwargs.get("max_window_size") is None and not args:
            unbounded_decompressor_inits += 1
        else:
            bounded_decompressor_inits += 1
        return real_decompressor(*args, **kwargs)

    compression._ZSTD_LOCAL.__dict__.clear()
    monkeypatch.setattr(compression.zstandard, "ZstdCompressor", _counting_compressor)
    monkeypatch.setattr(compression.zstandard, "ZstdDecompressor", _counting_decompressor)

    payload = "zstd-thread-local-check-" * 80
    zstd_prefix = bytes([compression._SENTINEL, compression._CODEC_ZSTD])

    # Repeated encode/decode/bounded-decode calls on one thread reuse one codec each.
    encoded = compression.encode(payload)
    assert encoded is not None and encoded.startswith(zstd_prefix)
    for _ in range(4):
        assert compression.encode(payload) == encoded
    assert compressor_inits == 1

    for _ in range(5):
        assert compression.decode(encoded) == payload
    assert unbounded_decompressor_inits == 1

    for _ in range(5):
        assert compression.decode(encoded, max_decoded_bytes=8192) == payload
    assert bounded_decompressor_inits == 1

    c1 = compression._get_compressor()
    c2 = compression._get_compressor()
    assert c1 is c2

    d1 = compression._get_decompressor()
    d2 = compression._get_decompressor()
    assert d1 is d2

    bounded_a = compression._get_decompressor(4096)
    bounded_b = compression._get_decompressor(4096)
    assert bounded_a is bounded_b
    assert bounded_a is not d1

    # Exceeding the bounded decompressor cache cap evicts oldest entries cleanly.
    for size in range(1024, 1024 + compression._MAX_BOUNDED_DECOMPRESSORS + 5):
        compression._get_decompressor(size)
    assert len(compression._ZSTD_LOCAL.bounded_decompressors) <= (
        compression._MAX_BOUNDED_DECOMPRESSORS
    )

    # Corrupted frame raises ZstdError without poisoning the thread-local decompressor.
    with pytest.raises(ZstdError):
        compression.decode(zstd_prefix + b"not-a-valid-zstd-frame")
    assert compression.decode(encoded) == payload

    # Bounded decode still enforces max_decoded_bytes.
    with pytest.raises(ValueError, match="exceeds size limit"):
        compression.decode(encoded, max_decoded_bytes=32)

    # Distinct OS threads hold distinct codec instances and round-trip concurrently.
    barrier = threading.Barrier(2)

    def _worker(idx: int) -> tuple[int, int, str]:
        barrier.wait(timeout=5)
        text_val = f"worker-{idx}-" + ("payload" * 100)
        blob = compression.encode(text_val)
        return (
            id(compression._get_compressor()),
            id(compression._get_decompressor()),
            compression.decode(blob) or "",
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(_worker, range(2)))
    assert all(decoded.startswith(f"worker-{idx}-") for idx, (_, _, decoded) in enumerate(results))
    assert len({comp_id for comp_id, _, _ in results}) == 2
    assert len({decomp_id for _, decomp_id, _ in results}) == 2


@pytest.mark.asyncio
async def test_list_sessions_excludes_side_chats_in_one_sql_query(
    auth_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Side-chat exclusion runs in SQL without re-reading pages across runs of side chats."""
    monkeypatch.setattr(PullRequestRefresher, "request", lambda _self, _sid: None)
    s1 = await _create_session(auth_client, title="regular-1")
    for idx in range(5):
        await _create_session(
            auth_client,
            title=f"side-{idx}",
            labels={SIDE_CHAT_LABEL_KEY: s1},
        )
    s2 = await _create_session(auth_client, title="regular-2")
    s3 = await _create_session(auth_client, title="regular-3")

    engine = get_or_create_engine(db_uri)
    with capture_sql(engine) as statements:
        page1 = await auth_client.get(
            "/v1/sessions",
            params={"limit": 2, "order": "desc", "sort_by": "created_at"},
            headers=OWNER,
        )
    assert page1.status_code == 200, page1.text
    body1 = page1.json()
    assert [row["id"] for row in body1["data"]] == [s3, s2]
    assert body1["has_more"] is True

    # Exactly one SELECT on conversations (not a multi-read loop through side chats).
    conv_selects = [
        stmt
        for stmt in statements
        if "FROM conversations" in stmt and "conversation_labels" in stmt
    ]
    assert len(conv_selects) == 1

    # Cursor continuation skips all 5 consecutive side chats and lands on s1.
    page2 = await auth_client.get(
        "/v1/sessions",
        params={"limit": 2, "order": "desc", "sort_by": "created_at", "after": body1["last_id"]},
        headers=OWNER,
    )
    assert page2.status_code == 200, page2.text
    body2 = page2.json()
    assert [row["id"] for row in body2["data"]] == [s1]
    assert body2["has_more"] is False

    # include_side_chats=true still surfaces side chats.
    all_rows = await auth_client.get(
        "/v1/sessions",
        params={"limit": 20, "include_side_chats": "true"},
        headers=OWNER,
    )
    assert all_rows.status_code == 200, all_rows.text
    assert len(all_rows.json()["data"]) == 8

    # Store-level before cursor pagination with exclude_side_chats=True skips side chats too.
    store = SqlAlchemyConversationStore(db_uri)
    before_page = store.list_conversations(
        limit=2,
        before=s1,
        order="desc",
        sort_by="created_at",
        exclude_side_chats=True,
    )
    assert [conv.id for conv in before_page.data] == [s3, s2]


@pytest.mark.asyncio
async def test_list_and_get_conversations_defer_detail_blobs(
    auth_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """List and watched reads omit inference_snapshot and terminal_launch_args from SQL."""
    from omnigent.db.db_models import SqlConversationMetadata

    monkeypatch.setattr(PullRequestRefresher, "request", lambda _self, _sid: None)
    # Cold-SQL deferral assertions require cache misses across list/get/route reads.
    monkeypatch.setenv("OMNIGENT_HOT_READ_CACHE_TTL_S", "0")
    sid = await _create_session(auth_client, title="with-blobs")
    store = SqlAlchemyConversationStore(db_uri)
    store.set_session_usage(sid, {"total_tokens": 123})
    store.add_open_question(sid, "q1", {"id": "q1", "question": "Proceed?", "options": ["Yes"]})
    with store._session("test_seed_detail_blobs") as meta_sess:
        meta = meta_sess.query(SqlConversationMetadata).filter_by(id=sid).one()
        meta.inference_snapshot = json.dumps({"provider": "example", "models": ["m1"] * 50})
        meta.terminal_launch_args = json.dumps(["--example-flag"])

    engine = get_or_create_engine(db_uri)
    with capture_sql(engine) as list_sql:
        listed = store.list_conversations(limit=10, include_detail_blobs=False)
    meta_list_sql = [s for s in list_sql if "omnigent_conversation_metadata" in s]
    assert meta_list_sql
    assert all("inference_snapshot" not in s for s in meta_list_sql)
    assert all("terminal_launch_args" not in s for s in meta_list_sql)
    conv = next(c for c in listed.data if c.id == sid)
    assert conv.inference_snapshot is None
    assert conv.terminal_launch_args is None
    assert conv.session_usage == {"total_tokens": 123}
    assert conv.open_questions == {"q1": {"id": "q1", "question": "Proceed?", "options": ["Yes"]}}

    with capture_sql(engine) as get_sql:
        fetched = store.get_conversations([sid], include_detail_blobs=False)
    meta_get_sql = [s for s in get_sql if "omnigent_conversation_metadata" in s]
    assert meta_get_sql
    assert all("inference_snapshot" not in s for s in meta_get_sql)
    assert all("terminal_launch_args" not in s for s in meta_get_sql)
    assert fetched[sid].inference_snapshot is None
    assert fetched[sid].terminal_launch_args is None
    assert fetched[sid].session_usage == {"total_tokens": 123}

    # Route-level GET /v1/sessions uses the deferred path too.
    with capture_sql(engine) as route_sql:
        response = await auth_client.get("/v1/sessions", params={"limit": 10}, headers=OWNER)
    assert response.status_code == 200, response.text
    meta_route_sql = [
        s for s in route_sql if "omnigent_conversation_metadata" in s and "pull_requests" not in s
    ]
    assert meta_route_sql
    assert all("inference_snapshot" not in s for s in meta_route_sql)
    assert all("terminal_launch_args" not in s for s in meta_route_sql)

    # Full get_conversation still returns both detail blobs.
    full = store.get_conversation(sid)
    assert full is not None
    assert full.inference_snapshot == {"provider": "example", "models": ["m1"] * 50}
    assert full.terminal_launch_args == ["--example-flag"]


def test_ws_session_updates_defers_detail_blobs(
    auth_app: FastAPI, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WS /v1/sessions/updates omits inference_snapshot and terminal_launch_args from SQL."""
    from omnigent.db.db_models import SqlConversationMetadata

    monkeypatch.setattr(PullRequestRefresher, "request", lambda _self, _sid: None)
    with TestClient(auth_app) as tc:
        resp = post_session_bundle(
            tc.post,
            "/v1/sessions",
            build_agent_bundle(name="hello_world"),
            metadata={"title": "ws-deferred-blobs"},
            headers=OWNER,
        )
        assert resp.status_code == 201, resp.text
        sid = resp.json()["session_id"]

        store = SqlAlchemyConversationStore(db_uri)
        with store._session("test_seed_ws_detail_blobs") as meta_sess:
            meta = meta_sess.query(SqlConversationMetadata).filter_by(id=sid).one()
            meta.inference_snapshot = json.dumps({"provider": "example", "models": ["m1"] * 20})
            meta.terminal_launch_args = json.dumps(["--ws-flag"])

        engine = get_or_create_engine(db_uri)
        with capture_sql(engine) as ws_sql:
            with tc.websocket_connect("/v1/sessions/updates", headers=OWNER) as ws:
                ws.send_text(json.dumps({"type": "watch", "session_ids": [sid]}))
                snapshot: dict[str, Any] | None = None
                for _ in range(20):
                    frame = json.loads(ws.receive_text())
                    if frame.get("type") == "snapshot":
                        snapshot = frame
                        break
                assert snapshot is not None
                assert any(item["id"] == sid for item in snapshot["items"])

    meta_ws_sql = [
        s for s in ws_sql if "omnigent_conversation_metadata" in s and "pull_requests" not in s
    ]
    assert meta_ws_sql
    assert all("inference_snapshot" not in s for s in meta_ws_sql)
    assert all("terminal_launch_args" not in s for s in meta_ws_sql)


def test_pr_store_fast_decode_and_read_refresh_inputs(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fast decode matches Pydantic semantics and read_refresh_inputs skips decode when gated."""
    sid = uuid.uuid4().hex
    conv_store = SqlAlchemyConversationStore(db_uri)
    conv_store.create_conversation(conversation_id=sid)
    host_id = uuid.uuid4().hex
    conv_store.set_host_id(
        sid, host_id, workspace="/tmp/example-workspace", git_branch="feature/fast-decode"
    )

    pr_store = SessionPullRequestStore(db_uri)
    report = PullRequestReport(
        url=PR_URL,
        provider="github",
        host="github.com",
        repository="example/perf",
        number=99,
        relationship="created",
        first_seen_at=100.0,
        last_seen_at=150.0,
        title="Fast decode",
    )
    pr_store.apply_report(sid, [report], complete=True)

    # Decode via fast path without touching Pydantic, and verify parity with Pydantic.
    raw_payload: dict[str, Any] = {
        "version": 1,
        "synced_at": 200,
        "ended_run_id": "run_1",
        "prs": [
            {
                "url": PR_URL,
                "provider": "github",
                "host": "github.com",
                "repository": "example/perf",
                "number": 99,
                "relationship": "reviewed",
                "source": "native_hook",
                "first_seen_at": 100,
                "last_seen_at": 150.5,
                "title": "Title",
                "state": "OPEN",
                "is_draft": False,
                "state_checked_at": 190,
                "run_id": "run_0",
            }
        ],
        "unlinked": [{"url": "https://github.com/example/perf/pull/1", "unlinked_at": 50}],
    }
    raw_doc = json.dumps(raw_payload)
    real_adapter = pr_store_module._DOCUMENT
    pydantic_calls = 0

    class _SpyAdapter:
        def validate_python(self, value: Any) -> Any:
            nonlocal pydantic_calls
            pydantic_calls += 1
            return real_adapter.validate_python(value)

        def dump_json(self, value: Any) -> bytes:
            return real_adapter.dump_json(value)

    monkeypatch.setattr(pr_store_module, "_DOCUMENT", _SpyAdapter())
    doc = _decode(raw_doc)
    assert pydantic_calls == 0
    fast_direct = _fast_decode_document(raw_payload)
    assert fast_direct is not None
    normalized_copy = copy.deepcopy(raw_payload)
    normalized_copy["prs"][0]["relationship"] = "worked_on"
    assert fast_direct == real_adapter.validate_python(normalized_copy)
    assert doc == fast_direct
    assert doc.synced_at == 200.0
    assert doc.ended_run_id == "run_1"
    assert len(doc.prs) == 1
    assert doc.prs[0].relationship == "worked_on"
    assert doc.prs[0].state == "OPEN"
    assert doc.prs[0].state_checked_at == 190.0
    assert len(doc.unlinked) == 1

    # Malformed documents still raise UnreadablePullRequestsError.
    with pytest.raises(UnreadablePullRequestsError):
        _decode('{"synced_at": "not-a-number", "prs": []}')
    with pytest.raises(UnreadablePullRequestsError):
        _decode('{"prs": [{"url": 123}]}')
    with pytest.raises(UnreadablePullRequestsError):
        _decode("{not json")

    # read_refresh_inputs skips _decode when should_decode returns False.
    decode_calls = 0
    real_decode = _decode

    def _counting_decode(raw: str | None) -> Any:
        nonlocal decode_calls
        decode_calls += 1
        return real_decode(raw)

    monkeypatch.setattr("omnigent.stores.session_pull_request_store._decode", _counting_decode)
    skipped = pr_store.read_refresh_inputs(sid, should_decode=lambda _r, _h: False)
    assert skipped is not None
    assert skipped.host_id == host_id
    assert skipped.git_branch == "feature/fast-decode"
    assert skipped.stored is None
    assert decode_calls == 0

    decoded = pr_store.read_refresh_inputs(sid, should_decode=lambda _r, _h: True)
    assert decoded is not None
    assert decoded.stored is not None
    assert decoded.stored.synced is True
    assert [entry.url for entry in decoded.stored.entries] == [PR_URL]
    assert decode_calls == 1

    # Raw SQL updates remain immediately visible (no stale cache).
    engine = get_or_create_engine(db_uri)
    with engine.begin() as conn:
        conn.execute(text("UPDATE omnigent_conversation_metadata SET pull_requests = NULL"))
    after_raw = pr_store.read(sid)
    assert after_raw is not None
    assert after_raw.synced is False
    assert after_raw.entries == []


@pytest.mark.asyncio
async def test_list_gates_pr_refresh_and_refresh_avoids_redundant_reads(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """List skips unrefreshable sessions; background refresh runs 1 metadata query on no-ops."""
    conv_store = SqlAlchemyConversationStore(db_uri)
    pr_store = session_pull_requests.open_store(conv_store)
    assert pr_store is not None

    offline_sid = await _create_session(auth_client, title="offline")
    nongit_synced_sid = await _create_session(auth_client, title="nongit-synced")
    online_unsynced_sid = await _create_session(auth_client, title="online-unsynced")

    offline_host = uuid.uuid4().hex
    online_host = uuid.uuid4().hex
    conv_store.set_host_id(offline_sid, offline_host, workspace="/tmp/offline")
    conv_store.set_host_id(nongit_synced_sid, online_host, workspace="/tmp/nongit")
    conv_store.set_host_id(
        online_unsynced_sid, online_host, workspace="/tmp/online", git_branch="main"
    )
    pr_store.apply_report(nongit_synced_sid, [], complete=True)

    connected_hosts: set[str] = {online_host}
    host_registry = auth_app.state.host_registry
    monkeypatch.setattr(
        host_registry,
        "get",
        lambda host_id: object() if host_id in connected_hosts else None,
    )

    requested: list[str] = []
    monkeypatch.setattr(
        PullRequestRefresher, "request", lambda _self, session_id: requested.append(session_id)
    )

    resp1 = await auth_client.get("/v1/sessions", params={"limit": 20}, headers=OWNER)
    assert resp1.status_code == 200, resp1.text
    assert requested == [online_unsynced_sid]

    # Once offline_host comes online, listing schedules offline_sid too (not poisoned).
    requested.clear()
    connected_hosts.add(offline_host)
    resp2 = await auth_client.get("/v1/sessions", params={"limit": 20}, headers=OWNER)
    assert resp2.status_code == 200, resp2.text
    assert set(requested) == {offline_sid, online_unsynced_sid}

    # Now exercise _refresh_session_pull_requests directly.
    connected_hosts.remove(offline_host)
    async with auth_app.router.lifespan_context(auth_app):
        refresher = session_pull_requests._installed
        assert refresher is not None and refresher._refresh is not None
        refresh_fn = refresher._refresh

    engine = get_or_create_engine(db_uri)

    # 1. Offline no-op: 1 metadata SELECT, 0 conversations/labels queries, 0 PR decodes.
    decode_calls = 0
    real_decode = _decode

    def _spy_decode(raw: str | None) -> Any:
        nonlocal decode_calls
        decode_calls += 1
        return real_decode(raw)

    monkeypatch.setattr("omnigent.stores.session_pull_request_store._decode", _spy_decode)
    with capture_sql(engine) as offline_sql:
        await refresh_fn(offline_sid)
    offline_selects = [s for s in offline_sql if s.lstrip().upper().startswith("SELECT")]
    assert len(offline_selects) == 1
    assert "omnigent_conversation_metadata" in offline_selects[0]
    assert "FROM conversations" not in offline_selects[0]
    assert decode_calls == 0

    # 2. Online non-git synced empty no-op: 1 metadata SELECT, 0 conversations/labels queries.
    with capture_sql(engine) as nongit_sql:
        await refresh_fn(nongit_synced_sid)
    nongit_selects = [s for s in nongit_sql if s.lstrip().upper().startswith("SELECT")]
    assert len(nongit_selects) == 1
    assert "omnigent_conversation_metadata" in nongit_selects[0]
    assert "FROM conversations" not in nongit_selects[0]

    # 3. Active refresh: does not call pull_request_store.read a second time inside _github_params.
    read_calls = 0
    orig_read = SessionPullRequestStore.read

    def _spy_read(self: SessionPullRequestStore, conversation_id: str) -> Any:
        nonlocal read_calls
        read_calls += 1
        return orig_read(self, conversation_id)

    monkeypatch.setattr(SessionPullRequestStore, "read", _spy_read)

    async def _fake_read_workspace_from_host(
        *,
        host_registry: object,
        host_conn: object,
        op: str,
        workspace: str,
        session_id: str,
        params: dict[str, Any],
    ) -> dict[str, Any]:
        assert op == "github_info"
        assert params.get("background") == "1"
        return {"available": True, "tracking_available": True, "prs": []}

    from omnigent.errors import ErrorCode, OmnigentError

    async def _runner_offline(*_args: object, **_kwargs: object) -> None:
        raise OmnigentError("runner offline", code=ErrorCode.RUNNER_UNAVAILABLE)

    monkeypatch.setattr(
        "omnigent.server.routes.sessions.routes_resources._get_runner_client_for_resource_access",
        _runner_offline,
    )
    monkeypatch.setattr(
        "omnigent.server.routes._host_filesystem.read_workspace_from_host",
        _fake_read_workspace_from_host,
    )
    await refresh_fn(online_unsynced_sid)
    assert read_calls == 0
    synced = orig_read(pr_store, online_unsynced_sid)
    assert synced is not None and synced.synced is True
