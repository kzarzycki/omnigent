"""Unit and integration tests for PR 4 read-path and auth optimizations."""

from __future__ import annotations

import asyncio
import contextlib
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from unittest.mock import Mock
from uuid import UUID, uuid4

import jwt
import pytest
from sqlalchemy import event
from starlette.requests import HTTPConnection

from omnigent.db.account_authority import account_generation
from omnigent.db.db_models import workspace_scope
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server import session_live_state
from omnigent.server.accounts_config import AccountsConfig
from omnigent.server.accounts_store import SqlAlchemyAccountStore
from omnigent.server.auth import (
    LEVEL_EDIT,
    LEVEL_OWNER,
    LEVEL_READ,
    AccountAuthenticationMiddleware,
    UnifiedAuthProvider,
)
from omnigent.server.device_grant_store import DeviceGrantStore, hash_secret
from omnigent.server.host_session_recovery import HostSessionRecoverer
from omnigent.server.oidc import mint_session_token
from omnigent.server.permissions import check_session_access
from omnigent.server.routes._auth_helpers import (
    is_session_owner,
    require_access_and_level_sync,
)
from omnigent.server.routes.device_auth import mint_delegated_token
from omnigent.server.session_families import project_families
from omnigent.session_recovery import SessionRecovery
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.util.single_flight import SingleFlightGroup
from tests._helpers.polling import poll_until

_SECRET = b"test-cookie-secret-32-bytes-long!"
_AGENT_ID = "00000000000000000000000000000001"


def _accounts_config() -> AccountsConfig:
    return AccountsConfig(
        cookie_secret=_SECRET,
        session_ttl_hours=24,
        base_url="http://localhost",
        init_admin_password=None,
        invite_ttl_seconds=3600,
        magic_ttl_seconds=900,
    )


def _make_scope(
    path: str = "/v1/sessions",
    *,
    bearer: str | None = None,
    cookie: str | None = None,
) -> dict[str, Any]:
    headers: list[tuple[bytes, bytes]] = []
    if bearer is not None:
        headers.append((b"authorization", f"Bearer {bearer}".encode()))
    if cookie is not None:
        headers.append((b"cookie", cookie.encode()))
    return {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": headers,
        "client": ("127.0.0.1", 12345),
        "server": ("127.0.0.1", 8000),
    }


def _record_selects(engine: Any) -> tuple[list[str], Any]:
    selects: list[str] = []

    def listener(_conn: object, _cursor: object, statement: str, *_args: object) -> None:
        if statement.lstrip().lower().startswith("select"):
            selects.append(statement)

    event.listen(engine, "before_cursor_execute", listener)
    return selects, lambda: event.remove(engine, "before_cursor_execute", listener)


def _record_checkouts(engine: Any) -> tuple[list[int], Any]:
    count = [0]

    def listener(_dbapi_conn: object, _conn_record: object, _conn_proxy: object) -> None:
        count[0] += 1

    event.listen(engine, "checkout", listener)
    return count, lambda: event.remove(engine, "checkout", listener)


# ── SingleFlightGroup ───────────────────────────────────────────────


def test_single_flight_coalesces_concurrent_misses() -> None:
    group: SingleFlightGroup[str, str] = SingleFlightGroup()
    cache: dict[str, str] = {}
    entered = threading.Event()
    release = threading.Event()
    calls = [0]

    def load(_gen: int) -> str:
        calls[0] += 1
        entered.set()
        assert release.wait(timeout=5.0)
        cache["k"] = "fresh"
        return "fresh"

    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = [
            pool.submit(
                group.run,
                "k",
                generation=lambda: 0,
                lookup=lambda: cache.get("k"),
                load=load,
            )
            for _ in range(6)
        ]
        assert entered.wait(timeout=5.0)
        poll_until(lambda: group.waiter_count("k") == 5, timeout_s=5.0)
        release.set()
        results = [f.result(timeout=5.0) for f in futures]

    assert results == ["fresh"] * 6
    assert calls[0] == 1


def test_single_flight_waiter_rereads_after_concurrent_invalidation() -> None:
    group: SingleFlightGroup[str, str] = SingleFlightGroup()
    gen = [1]
    entered = threading.Event()
    release_first = threading.Event()
    calls = [0]

    def load(sampled_gen: int) -> str:
        calls[0] += 1
        if calls[0] == 1:
            entered.set()
            assert release_first.wait(timeout=5.0)
            return f"stale-{sampled_gen}"
        return f"fresh-{sampled_gen}"

    with ThreadPoolExecutor(max_workers=2) as pool:
        leader = pool.submit(
            group.run, "k", generation=lambda: gen[0], lookup=lambda: None, load=load
        )
        assert entered.wait(timeout=5.0)
        waiter = pool.submit(
            group.run, "k", generation=lambda: gen[0], lookup=lambda: None, load=load
        )
        poll_until(lambda: group.waiter_count("k") == 1, timeout_s=5.0)
        # Concurrent mutation bumps generation while leader is mid-flight.
        gen[0] = 2
        release_first.set()
        assert leader.result(timeout=5.0) == "stale-1"
        assert waiter.result(timeout=5.0) == "fresh-2"

    assert calls[0] == 2


def test_single_flight_propagates_error_without_deadlocking_waiters() -> None:
    group: SingleFlightGroup[str, str] = SingleFlightGroup()
    entered = threading.Event()
    release = threading.Event()

    def failing_load(_gen: int) -> str:
        entered.set()
        assert release.wait(timeout=5.0)
        raise RuntimeError("boom")

    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = [
            pool.submit(
                group.run,
                "k",
                generation=lambda: 0,
                lookup=lambda: None,
                load=failing_load,
            )
            for _ in range(3)
        ]
        assert entered.wait(timeout=5.0)
        poll_until(lambda: group.waiter_count("k") == 2, timeout_s=5.0)
        release.set()
        caught: list[RuntimeError] = []
        for fut in futures:
            with pytest.raises(RuntimeError, match="boom") as exc_info:
                fut.result(timeout=5.0)
            caught.append(exc_info.value)

    # Leader and waiters must not share a single exception instance / traceback.
    assert len({id(exc) for exc in caught}) == 3
    causes = [exc.__cause__ for exc in caught if exc.__cause__ is not None]
    assert len(causes) == 2
    assert all(isinstance(cause, RuntimeError) and str(cause) == "boom" for cause in causes)

    # Subsequent load after failure runs cleanly.
    assert group.run("k", generation=lambda: 0, lookup=lambda: None, load=lambda _g: "ok") == "ok"

    # A non-Exception BaseException in the leader must not kill waiters; they retry cleanly.
    ki_entered = threading.Event()
    ki_release = threading.Event()
    ki_calls = [0]

    def interrupt_then_recover(_gen: int) -> str:
        ki_calls[0] += 1
        if ki_calls[0] == 1:
            ki_entered.set()
            assert ki_release.wait(timeout=5.0)
            raise KeyboardInterrupt("leader interrupted")
        return "recovered"

    with ThreadPoolExecutor(max_workers=2) as pool:
        leader = pool.submit(
            group.run,
            "k-ki",
            generation=lambda: 0,
            lookup=lambda: None,
            load=interrupt_then_recover,
        )
        assert ki_entered.wait(timeout=5.0)
        waiter = pool.submit(
            group.run,
            "k-ki",
            generation=lambda: 0,
            lookup=lambda: None,
            load=interrupt_then_recover,
        )
        poll_until(lambda: group.waiter_count("k-ki") == 1, timeout_s=5.0)
        ki_release.set()
        with pytest.raises(KeyboardInterrupt):
            leader.result(timeout=5.0)
        assert waiter.result(timeout=5.0) == "recovered"
    assert ki_calls[0] == 2


# ── Pillar 1: Session recovery read-path elimination ────────────────


@pytest.mark.parametrize("split_db", [False, True])
def test_bulk_session_recoveries_and_host_active_recovery_ids(
    tmp_path: Path, split_db: bool
) -> None:
    meta_uri = f"sqlite:///{tmp_path}/meta.db"
    conv_uri = f"sqlite:///{tmp_path}/conv.db" if split_db else None
    store = SqlAlchemyConversationStore(meta_uri, conversation_storage_location=conv_uri)
    host_id = uuid4().hex

    convs = [
        store.create_conversation(
            agent_id=_AGENT_ID, host_id=host_id, workspace="/tmp/ws", runner_id=f"r-{idx}"
        )
        for idx in range(5)
    ]
    active_1 = SessionRecovery(host_id, "r-1", 100, phase="pending", response_id="resp-1")
    active_2 = SessionRecovery(host_id, "r-2", 101, phase="active", response_id="resp-2")
    stopped = SessionRecovery(host_id, "r-3", 102, phase="stopped", response_id="resp-3")
    failed = SessionRecovery(host_id, "r-4", 103, phase="failed", response_id="resp-4")

    assert store.replace_session_recovery(convs[1].id, None, active_1)
    assert store.replace_session_recovery(convs[2].id, None, active_2)
    assert store.replace_session_recovery(convs[3].id, None, stopped)
    assert store.replace_session_recovery(convs[4].id, None, failed)

    # Bulk read executes a single SELECT and omits sessions without recovery labels.
    selects, detach = _record_selects(store._conv_engine)
    try:
        bulk = store.get_session_recoveries([c.id for c in convs] + [convs[1].id])
    finally:
        detach()
    assert len(selects) == 1
    assert bulk == {
        convs[1].id: active_1,
        convs[2].id: active_2,
        convs[3].id: stopped,
        convs[4].id: failed,
    }

    # Active-only listing returns only non-stopped/non-failed conversations in id order.
    expected_active = sorted([convs[1].id, convs[2].id])
    assert store.list_host_recovery_conversation_ids(host_id, active_only=True) == expected_active
    assert store.list_host_recovery_conversation_ids(host_id, active_only=True, limit=1) == [
        expected_active[0]
    ]
    assert store.list_host_recovery_conversation_ids(
        host_id, active_only=True, after=expected_active[0], limit=1
    ) == [expected_active[1]]

    # All-recovery listing includes stopped & failed.
    expected_all = sorted([convs[1].id, convs[2].id, convs[3].id, convs[4].id])
    assert store.list_host_recovery_conversation_ids(host_id, active_only=False) == expected_all

    # Workspace isolation.
    with workspace_scope(77):
        assert store.get_session_recoveries([convs[1].id]) == {}
        assert store.list_host_recovery_conversation_ids(host_id, active_only=True) == []


@pytest.mark.asyncio
async def test_retire_disabled_skips_sessions_without_active_recovery(tmp_path: Path) -> None:
    db_uri = f"sqlite:///{tmp_path}/retire.db"
    store = SqlAlchemyConversationStore(db_uri)
    host_store = HostStore(db_uri)
    host_id = uuid4().hex
    host_store.upsert_on_connect(host_id=host_id, name="dev-host", user_id="alice")

    # 12 historical sessions with no recovery, plus 1 active and 1 already stopped.
    convs = [
        store.create_conversation(
            agent_id=_AGENT_ID, host_id=host_id, workspace="/tmp/ws", runner_id=f"r-{idx}"
        )
        for idx in range(14)
    ]
    active = SessionRecovery(host_id, "r-0", 100, phase="pending", response_id="resp-0")
    stopped = SessionRecovery(host_id, "r-1", 101, phase="stopped", response_id="resp-1")
    assert store.replace_session_recovery(convs[0].id, None, active)
    assert store.replace_session_recovery(convs[1].id, None, stopped)

    connection = Mock(host_id=host_id, owner="alice")
    connection.hello = Mock(recover_interrupted_sessions=False)
    hosts = Mock()
    hosts.get.return_value = connection
    service = HostSessionRecoverer(
        store,
        hosts,
        host_store,
        Mock(),
        Mock(),
        deployment_gate=False,
    )

    single_reads = Mock(wraps=store.get_session_recovery)
    store.get_session_recovery = single_reads  # type: ignore[method-assign]

    await service.retire_disabled(connection)
    # Bulk path never falls back to N+1 per-session get_session_recovery.
    assert single_reads.call_count == 0
    retired = store.get_session_recovery(convs[0].id)
    assert retired is not None and retired.phase == "stopped"

    # Re-running with zero active recoveries uses 1 recovery query and 0 writes.
    selects, detach = _record_selects(store._engine)
    try:
        await service.retire_disabled(connection)
    finally:
        detach()
    label_selects = [s for s in selects if "conversation_labels" in s.lower()]
    assert len(label_selects) == 1


def test_record_recovery_turn_reads_conversation_once_and_shares_checkout(tmp_path: Path) -> None:
    db_uri = f"sqlite:///{tmp_path}/live.db"
    store = SqlAlchemyConversationStore(db_uri)
    host_id = uuid4().hex
    conv = store.create_conversation(
        agent_id=_AGENT_ID, host_id=host_id, workspace="/tmp/ws", runner_id="runner-1"
    )
    service = HostSessionRecoverer(store, Mock(), HostStore(db_uri), Mock(), Mock())

    session_live_state.configure(store, host_session_recoverer=service)
    try:
        get_conv_spy = Mock(wraps=store.get_conversation)
        store.get_conversation = get_conv_spy  # type: ignore[method-assign]

        # Short-circuits with 0 DB reads when runner_id or unfinished response_id is missing.
        session_live_state.record_recovery_turn(store, conv.id, None, "r1", finished=False)
        session_live_state.record_recovery_turn(store, conv.id, "runner-1", None, finished=False)
        assert get_conv_spy.call_count == 0

        # Finished with no existing recovery: 1 get_conversation, 1 pool checkout, 0 writes.
        checkouts, detach = _record_checkouts(store._engine)
        try:
            session_live_state.record_recovery_turn(
                store, conv.id, "runner-1", "resp-1", finished=True
            )
        finally:
            detach()
        assert get_conv_spy.call_count == 1
        assert checkouts[0] == 1

        # Start turn: still 1 get_conversation and writes active recovery outside read scope.
        get_conv_spy.reset_mock()
        session_live_state.record_recovery_turn(
            store, conv.id, "runner-1", "resp-2", finished=False
        )
        assert get_conv_spy.call_count == 1
        rec = store.get_session_recovery(conv.id)
        assert rec is not None and rec.phase == "active" and rec.response_id == "resp-2"
    finally:
        session_live_state.configure(None)


# ── Pillar 2: Snapshot inputs & require_access_and_level_sync ───────


def test_get_conversation_parent_id_and_lightweight_access_check(tmp_path: Path) -> None:
    db_uri = f"sqlite:///{tmp_path}/acl.db"
    conv_store = SqlAlchemyConversationStore(db_uri)
    perm_store = SqlAlchemyPermissionStore(db_uri)
    perm_store.ensure_user("alice", is_admin=False)
    perm_store.ensure_user("bob", is_admin=False)

    root = conv_store.create_conversation(agent_id=_AGENT_ID)
    child = conv_store.create_conversation(agent_id=_AGENT_ID, parent_conversation_id=root.id)
    perm_store.grant("alice", root.id, LEVEL_OWNER)
    perm_store.grant("bob", root.id, LEVEL_READ)

    selects, detach = _record_selects(conv_store._conv_engine)
    try:
        assert conv_store.get_conversation_parent_id(root.id) == (True, None)
        assert conv_store.get_conversation_parent_id(child.id) == (True, root.id)
        assert conv_store.get_conversation_parent_id(uuid4().hex) == (False, None)
    finally:
        detach()
    assert len(selects) == 3
    assert all(
        "conversation_metadata" not in s and "conversation_labels" not in s for s in selects
    )

    # Lightweight require_access_and_level_sync skips metadata & labels while preserving auth.
    selects, detach = _record_selects(conv_store._conv_engine)
    try:
        root_access = require_access_and_level_sync(
            "alice", root.id, LEVEL_READ, perm_store, conv_store, load_conversation=False
        )
        assert root_access.level == LEVEL_OWNER
        assert root_access.user_grant_level == LEVEL_OWNER
        assert root_access.conversation is None
        assert root_access.conversation_verified is True

        child_access = require_access_and_level_sync(
            "alice", child.id, LEVEL_READ, perm_store, conv_store, load_conversation=False
        )
        assert child_access.conversation is None
        assert child_access.conversation_verified is True
    finally:
        detach()
    assert all(
        "conversation_metadata" not in s and "conversation_labels" not in s for s in selects
    )

    # A grant that doesn't decide it needs the row: its project may give more access.
    with pytest.raises(OmnigentError) as exc_info:
        require_access_and_level_sync(
            "bob", root.id, LEVEL_EDIT, perm_store, conv_store, load_conversation=False
        )
    assert exc_info.value.code == ErrorCode.FORBIDDEN

    # check_session_access on child also uses lightweight parent lookup.
    selects, detach = _record_selects(conv_store._conv_engine)
    try:
        assert check_session_access("alice", child.id, LEVEL_EDIT, perm_store, conv_store) is True
        assert check_session_access("bob", child.id, LEVEL_EDIT, perm_store, conv_store) is False
    finally:
        detach()
    assert all(
        "conversation_metadata" not in s and "conversation_labels" not in s for s in selects
    )


def test_is_session_owner_and_project_families_reuse_resolved_grant(tmp_path: Path) -> None:
    db_uri = f"sqlite:///{tmp_path}/owner.db"
    conv_store = SqlAlchemyConversationStore(db_uri)
    perm_store = SqlAlchemyPermissionStore(db_uri)
    perm_store.ensure_user("alice", is_admin=False)
    perm_store.ensure_user("bob", is_admin=True)

    from sqlalchemy import update

    from omnigent.db.db_models import SqlConversationMetadata

    root = conv_store.create_conversation(agent_id=_AGENT_ID)
    with conv_store._session("set_test_family") as session:
        session.execute(
            update(SqlConversationMetadata)
            .where(SqlConversationMetadata.id == root.id)
            .values(family_id=root.id)
        )
        session.commit()
    root_reloaded = conv_store.get_conversation(root.id)
    assert root_reloaded is not None
    root = root_reloaded
    child = conv_store.create_conversation(agent_id=_AGENT_ID, parent_conversation_id=root.id)
    perm_store.grant("alice", root.id, LEVEL_OWNER)
    perm_store.grant("bob", root.id, LEVEL_EDIT)

    auth_provider = Mock()
    get_spy = Mock(wraps=perm_store.get)
    perm_store.get = get_spy  # type: ignore[method-assign]

    # Root with known_user_grant_level avoids permission_store.get entirely.
    assert (
        is_session_owner(
            "alice",
            root,
            auth_provider=auth_provider,
            permission_store=perm_store,
            known_user_grant_level=LEVEL_OWNER,
        )
        is True
    )
    assert (
        is_session_owner(
            "bob",
            root,
            auth_provider=auth_provider,
            permission_store=perm_store,
            known_user_grant_level=LEVEL_EDIT,
        )
        is False
    )
    assert get_spy.call_count == 0

    # Sub-agent still checks its root session (cannot trust child's own grant level).
    assert (
        is_session_owner(
            "alice",
            child,
            auth_provider=auth_provider,
            permission_store=perm_store,
            known_user_grant_level=None,
        )
        is True
    )
    assert get_spy.call_count == 1

    # project_families skips list_for_sessions when ownership is already known.
    list_spy = Mock(wraps=perm_store.list_for_sessions)
    perm_store.list_for_sessions = list_spy  # type: ignore[method-assign]

    _, bob_families = project_families(
        conv_store, perm_store, [root], "bob", known_ownership={root.id: False}
    )
    assert bob_families == {}
    assert list_spy.call_count == 0

    _, alice_families = project_families(
        conv_store, perm_store, [root], "alice", known_ownership={root.id: True}
    )
    assert root.id in alice_families
    assert list_spy.call_count == 0


def test_permission_store_resolve_single_flight_and_check_access_cache(tmp_path: Path) -> None:
    db_uri = f"sqlite:///{tmp_path}/perm_sf.db"
    conv_store = SqlAlchemyConversationStore(db_uri)
    perm_store = SqlAlchemyPermissionStore(db_uri)
    perm_store.ensure_user("admin", is_admin=True)
    perm_store.ensure_user("alice", is_admin=False)
    conv = conv_store.create_conversation(agent_id=_AGENT_ID)
    perm_store.grant("alice", conv.id, LEVEL_EDIT)

    # Single-flight coalesces concurrent resolve_access misses into 1 DB session.
    entered = threading.Event()
    release = threading.Event()
    real_session = perm_store._session
    db_calls = [0]

    def slow_session(name: str) -> Any:
        if name == "resolve_access":
            db_calls[0] += 1
            entered.set()
            assert release.wait(timeout=5.0)
        return real_session(name)

    perm_store._session = slow_session  # type: ignore[method-assign]
    try:
        with ThreadPoolExecutor(max_workers=5) as pool:
            futures = [pool.submit(perm_store.resolve_access, "alice", conv.id) for _ in range(5)]
            assert entered.wait(timeout=5.0)
            poll_until(
                lambda: (
                    perm_store._resolve_single_flight.waiter_count((conv.id, "alice", None)) == 4
                ),
                timeout_s=5.0,
            )
            release.set()
            results = [f.result(timeout=5.0) for f in futures]
    finally:
        perm_store._session = real_session  # type: ignore[method-assign]

    assert db_calls[0] == 1
    assert all(r.user_grant_level == LEVEL_EDIT for r in results)

    # check_access serves from warm resolve cache with 0 DB selects and NO admin bypass.
    perm_store.resolve_access("admin", conv.id)
    selects, detach = _record_selects(perm_store._engine)
    try:
        assert perm_store.check_access("alice", conv.id, LEVEL_EDIT) is True
        assert perm_store.check_access("alice", conv.id, LEVEL_OWNER) is False
        # Admin has no direct/public grant on conv -> check_access must still return False.
        assert perm_store.check_access("admin", conv.id, LEVEL_READ) is False
    finally:
        detach()
    assert len(selects) == 0


def test_resolve_cache_canonicalizes_dashed_and_compact_session_uuids(tmp_path: Path) -> None:
    db_uri = f"sqlite:///{tmp_path}/perm_uuid_canon.db"
    conv_store = SqlAlchemyConversationStore(db_uri)
    perm_store = SqlAlchemyPermissionStore(db_uri)
    perm_store.ensure_user("alice", is_admin=False)
    conv = conv_store.create_conversation(agent_id=_AGENT_ID)
    compact_id = conv.id
    dashed_id = str(UUID(compact_id))
    assert dashed_id != compact_id

    # Direction 1: warm cache under dashed UUID, revoke under compact UUID.
    perm_store.grant("alice", compact_id, LEVEL_READ)
    assert perm_store.resolve_access("alice", dashed_id).user_grant_level == LEVEL_READ
    assert perm_store.try_resolve_access_cached("alice", compact_id) is not None
    assert perm_store.check_access("alice", dashed_id, LEVEL_READ) is True

    assert perm_store.revoke("alice", compact_id) is True
    assert perm_store.try_resolve_access_cached("alice", dashed_id) is None
    assert perm_store.try_resolve_access_cached("alice", compact_id) is None
    for cid in (dashed_id, compact_id):
        assert perm_store.check_access("alice", cid, LEVEL_READ) is False
        allowed, snapshot = perm_store.check_access_with_snapshot(
            "alice", cid, LEVEL_READ, project_id=None
        )
        assert allowed is False
        assert snapshot().user_grant_level is None

    # Direction 2: warm cache under compact UUID, revoke under dashed UUID.
    perm_store.grant("alice", compact_id, LEVEL_READ)
    assert perm_store.resolve_access("alice", compact_id).user_grant_level == LEVEL_READ
    assert perm_store.try_resolve_access_cached("alice", dashed_id) is not None
    assert perm_store.check_access("alice", compact_id, LEVEL_READ) is True

    assert perm_store.revoke("alice", dashed_id) is True
    assert perm_store.try_resolve_access_cached("alice", compact_id) is None
    assert perm_store.try_resolve_access_cached("alice", dashed_id) is None
    for cid in (compact_id, dashed_id):
        assert perm_store.check_access("alice", cid, LEVEL_READ) is False
        allowed, snapshot = perm_store.check_access_with_snapshot(
            "alice", cid, LEVEL_READ, project_id=None
        )
        assert allowed is False
        assert snapshot().user_grant_level is None


# ── Pillar 3: DeviceGrantStore single-flight + auth middleware fast path ─


def test_device_grant_is_revoked_single_flight_and_revoke_race(tmp_path: Path) -> None:
    db_uri = f"sqlite:///{tmp_path}/dg_sf.db"
    store = DeviceGrantStore(db_uri)
    grant = store.create_grant(
        uuid4().hex,
        device_code_hash=hash_secret("dc-1", _SECRET),
        user_code="ABCD-1234",
        client_id="cli",
        created_at=1000,
        expires_at=2000,
    )
    store.approve(grant.id, user_id="alice", now_epoch_seconds=1001)
    store.redeem_approved(
        grant.id, refresh_token_hash=hash_secret("rt-1", _SECRET), now_epoch_seconds=1002
    )
    assert store.peek_revoked_cache(grant.id) is None

    entered = threading.Event()
    release = threading.Event()
    real_session = store._session
    db_calls = [0]

    def slow_session(name: str) -> Any:
        if name == "select_device_grant_revocation_status":
            db_calls[0] += 1
            entered.set()
            assert release.wait(timeout=5.0)
        return real_session(name)

    store._session = slow_session  # type: ignore[method-assign]
    try:
        with ThreadPoolExecutor(max_workers=6) as pool:
            futures = [pool.submit(store.is_revoked, grant.id) for _ in range(6)]
            assert entered.wait(timeout=5.0)
            poll_until(
                lambda: store._revocation_single_flight.waiter_count((0, grant.id)) == 5,
                timeout_s=5.0,
            )
            release.set()
            assert [f.result(timeout=5.0) for f in futures] == [False] * 6
    finally:
        store._session = real_session  # type: ignore[method-assign]

    assert db_calls[0] == 1
    assert store.peek_revoked_cache(grant.id) is False
    with workspace_scope(42):
        assert store.peek_revoked_cache(grant.id) is None

    # Concurrent revoke while leader is mid-flight forces waiter to re-read True.
    store.clear_revocation_cache()
    entered2 = threading.Event()
    release2 = threading.Event()
    call_idx = [0]

    def racing_session(name: str) -> Any:
        if name == "select_device_grant_revocation_status":
            call_idx[0] += 1
            if call_idx[0] == 1:
                entered2.set()
                assert release2.wait(timeout=5.0)
        return real_session(name)

    store._session = racing_session  # type: ignore[method-assign]
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            leader = pool.submit(store.is_revoked, grant.id)
            assert entered2.wait(timeout=5.0)
            waiter = pool.submit(store.is_revoked, grant.id)
            poll_until(
                lambda: store._revocation_single_flight.waiter_count((0, grant.id)) == 1,
                timeout_s=5.0,
            )
            assert store.revoke(grant.id) is True
            release2.set()
            leader.result(timeout=5.0)
            assert waiter.result(timeout=5.0) is True
    finally:
        store._session = real_session  # type: ignore[method-assign]


@pytest.mark.asyncio
async def test_account_auth_middleware_warm_fast_path_and_shared_cold_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_uri = f"sqlite:///{tmp_path}/auth_mw.db"
    accounts = SqlAlchemyAccountStore(db_uri)
    grants = DeviceGrantStore(db_uri)
    created = accounts.create_user_with_password("alice", "pw-hash", is_admin=False)
    gen = created.account_generation
    assert gen is not None

    grant = grants.create_grant(
        uuid4().hex,
        device_code_hash=hash_secret("dc-mw", _SECRET),
        user_code="WXYZ-5678",
        client_id="cli",
        created_at=1000,
        expires_at=2000,
    )
    grants.approve(grant.id, user_id="alice", now_epoch_seconds=1001)
    grants.redeem_approved(
        grant.id, refresh_token_hash=hash_secret("rt-mw", _SECRET), now_epoch_seconds=1002
    )

    provider = UnifiedAuthProvider(
        source="accounts",
        accounts_config=_accounts_config(),
    )
    provider.set_account_check(accounts.accepts_generation)
    provider.set_grant_revocation_check(grants.is_revoked)

    token = mint_delegated_token(
        "alice",
        _SECRET,
        3600,
        "accounts",
        grant_id=grant.id,
        client_id="cli",
        jti=uuid4().hex,
        account_generation=gen,
        scope="delegated",
    )

    observed: list[tuple[str | None, str | None]] = []

    async def app(scope: dict[str, Any], _receive: Any, _send: Any) -> None:
        conn = HTTPConnection(scope)
        uid = provider.get_user_id(conn)
        observed.append((uid, account_generation(uid) if uid else None))

    middleware = AccountAuthenticationMiddleware(app, provider)

    # Cold request: falls back to to_thread, shares ONE checkout for account + grant reads.
    checkouts, detach = _record_checkouts(accounts._engine)
    try:
        await middleware(_make_scope("/v1/sessions", bearer=token), None, None)
    finally:
        detach()
    assert observed == [("alice", gen)]
    assert checkouts[0] == 1
    assert provider._cookie_cache == {}

    # Warm request: resolves purely in memory (0 to_thread calls, 0 jwt.decode, 0 DB checkouts).
    to_thread_spy = Mock(wraps=asyncio.to_thread)
    decode_spy = Mock(wraps=jwt.decode)
    monkeypatch.setattr(asyncio, "to_thread", to_thread_spy)
    monkeypatch.setattr(jwt, "decode", decode_spy)

    checkouts, detach = _record_checkouts(accounts._engine)
    try:
        await middleware(_make_scope("/v1/sessions", bearer=token), None, None)
        # Disallowed path for scoped token is still rejected on the fast path.
        await middleware(_make_scope("/auth/users", bearer=token), None, None)
    finally:
        detach()
    assert observed == [("alice", gen), ("alice", gen), (None, None)]
    assert to_thread_spy.call_count == 0
    assert decode_spy.call_count == 0
    assert checkouts[0] == 0

    # Revoking the grant immediately invalidates cache and rejects on next request.
    assert grants.revoke(grant.id) is True
    await middleware(_make_scope("/v1/sessions", bearer=token), None, None)
    assert observed[-1] == (None, None)

    # Now the revocation cache holds True: the warm fast path must still reject
    # the revoked grant in-memory without invoking asyncio.to_thread.
    assert grants.peek_revoked_cache(grant.id) is True
    to_thread_spy.reset_mock()
    assert provider.try_authenticate_cached(
        HTTPConnection(_make_scope("/v1/sessions", bearer=token))
    ) == (True, None, None)
    await middleware(_make_scope("/v1/sessions", bearer=token), None, None)
    assert observed[-1] == (None, None)
    assert to_thread_spy.call_count == 0

    # Revoking user sessions evicts decoded claims and accepted generations.
    session_jwt = mint_session_token("alice", _SECRET, 3600, "accounts", account_generation=gen)
    await middleware(_make_scope("/v1/sessions", bearer=session_jwt), None, None)
    assert observed[-1] == ("alice", gen)
    provider.revoke_user_sessions("alice")
    assert provider._decoded_token_cache == {}


def test_account_check_single_flight_and_revoke_race() -> None:
    provider = UnifiedAuthProvider(
        source="accounts",
        accounts_config=_accounts_config(),
    )
    entered = threading.Event()
    release = threading.Event()
    calls = [0]
    allow = [True]

    def check(_user_id: str, _gen: str) -> bool:
        calls[0] += 1
        if calls[0] == 1:
            entered.set()
            assert release.wait(timeout=5.0)
        return allow[0]

    provider.set_account_check(check)

    # Concurrent misses coalesce to 1 check.
    with ThreadPoolExecutor(max_workers=5) as pool:
        futures = [
            pool.submit(provider._cookie_account_accepted, "alice", "gen-1") for _ in range(5)
        ]
        assert entered.wait(timeout=5.0)
        poll_until(
            lambda: provider._accepted_single_flight.waiter_count((0, "alice", "gen-1")) == 4,
            timeout_s=5.0,
        )
        release.set()
        assert [f.result(timeout=5.0) for f in futures] == [True] * 5
    assert calls[0] == 1

    # Revocation mid-flight forces waiter to re-check and observe False.
    provider.revoke_user_sessions("alice")
    calls[0] = 0
    entered.clear()
    release.clear()
    with ThreadPoolExecutor(max_workers=2) as pool:
        leader = pool.submit(provider._cookie_account_accepted, "alice", "gen-1")
        assert entered.wait(timeout=5.0)
        waiter = pool.submit(provider._cookie_account_accepted, "alice", "gen-1")
        poll_until(
            lambda: provider._accepted_single_flight.waiter_count((0, "alice", "gen-1")) == 1,
            timeout_s=5.0,
        )
        allow[0] = False
        provider.revoke_user_sessions("alice")
        release.set()
        leader.result(timeout=5.0)
        assert waiter.result(timeout=5.0) is False


def test_is_revoked_generation_guard_blocks_stale_cache_store(tmp_path: Path) -> None:
    db_uri = f"sqlite:///{tmp_path}/dg_gen_guard.db"
    store = DeviceGrantStore(db_uri)
    grant = store.create_grant(
        uuid4().hex,
        device_code_hash=hash_secret("dc-gg", _SECRET),
        user_code="GGGG-1234",
        client_id="cli",
        created_at=1000,
        expires_at=2000,
    )
    store.approve(grant.id, user_id="alice", now_epoch_seconds=1001)
    store.redeem_approved(
        grant.id, refresh_token_hash=hash_secret("rt-gg", _SECRET), now_epoch_seconds=1002
    )

    # Pause after the leader reads False from SQLite and closes its session,
    # revoke the grant (bumping generation), then let the leader finish storing.
    read_done = threading.Event()
    release_store = threading.Event()
    real_session = store._session
    intercepted = [False]

    @contextlib.contextmanager
    def pausing_session(name: str) -> Any:
        if name == "select_device_grant_revocation_status" and not intercepted[0]:
            intercepted[0] = True
            with real_session(name) as session:
                yield session
            read_done.set()
            assert release_store.wait(timeout=5.0)
            return
        with real_session(name) as session:
            yield session

    store._session = pausing_session  # type: ignore[method-assign]
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            leader = pool.submit(store.is_revoked, grant.id)
            assert read_done.wait(timeout=5.0)
            assert store.revoke(grant.id) is True
            release_store.set()
            assert leader.result(timeout=5.0) is False
    finally:
        store._session = real_session  # type: ignore[method-assign]

    # Generation guard must prevent caching the stale False result.
    assert store.peek_revoked_cache(grant.id) is None
    assert store.is_revoked(grant.id) is True


def test_cookie_account_accepted_generation_guard_and_rejection_isolation() -> None:
    provider = UnifiedAuthProvider(
        source="accounts",
        accounts_config=_accounts_config(),
    )
    entered = threading.Event()
    release = threading.Event()

    def check(user_id: str, _gen: str) -> bool:
        if user_id == "alice":
            entered.set()
            assert release.wait(timeout=5.0)
            return True
        return False

    provider.set_account_check(check)

    # Generation guard: a revocation while alice's check is in flight blocks caching True.
    with ThreadPoolExecutor(max_workers=1) as pool:
        leader = pool.submit(provider._cookie_account_accepted, "alice", "gen-1")
        assert entered.wait(timeout=5.0)
        provider.revoke_user_sessions("alice")
        release.set()
        assert leader.result(timeout=5.0) is True
    assert provider._peek_account_accepted("alice", "gen-1") is False

    # Rejection isolation: rejecting bob must not bump global generation or drop alice's store.
    entered.clear()
    release.clear()
    gen_before = provider._accepted_generation_now()
    with ThreadPoolExecutor(max_workers=2) as pool:
        alice_future = pool.submit(provider._cookie_account_accepted, "alice", "gen-2")
        assert entered.wait(timeout=5.0)
        assert provider._cookie_account_accepted("bob", "stale-gen") is False
        assert provider._accepted_generation_now() == gen_before
        release.set()
        assert alice_future.result(timeout=5.0) is True
    assert provider._peek_account_accepted("alice", "gen-2") is True
