"""Tests for the in-memory host connection registry."""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass, field
from types import SimpleNamespace

import pytest

from omnigent.db.db_models import workspace_scope
from omnigent.host.frames import CAP_CODEX_PLAN_AT_LAUNCH, CAP_CODEX_SIDE_CHAT, HostHelloFrame
from omnigent.host_capabilities import HostPlacement
from omnigent.server.host_registry import HostRegistry, RunnerExitReports


@dataclass
class FakeWebSocket:
    """Minimal WebSocket fake for registry tests.

    Records sent text frames so tests can assert on outbound
    messages without a real network.

    :param sent: List of text frames sent via ``send_text``.
    """

    sent: list[str] = field(default_factory=list)

    async def send_text(self, data: str) -> None:
        """Record a sent frame.

        :param data: The text frame content.
        """
        self.sent.append(data)

    async def receive_text(self) -> str:
        """Block forever — tests don't read from the fake.

        :returns: Never returns in practice.
        """
        await asyncio.sleep(3600)
        return ""  # pragma: no cover


def _make_hello(name: str = "test-host", version: str = "0.1.0") -> HostHelloFrame:
    """Build a minimal HostHelloFrame for tests.

    :param name: Human-readable host name.
    :param version: Host software version, e.g. ``"0.24.0"``.
    :returns: A :class:`HostHelloFrame` with default values.
    """
    return HostHelloFrame(
        version=version,
        frame_protocol_version=1,
        name=name,
    )


def test_register_and_get() -> None:
    """
    Verify that a registered host can be retrieved by ID.

    If get() returns None after register(), the registry's
    internal dict is not being populated.
    """
    registry = HostRegistry()
    ws = FakeWebSocket()
    conn = registry.register("host_aaa", ws, _make_hello(), owner="alice")

    fetched = registry.get("host_aaa")
    assert fetched is conn
    assert fetched is not None
    assert fetched.host_id == "host_aaa"
    assert fetched.owner == "alice"
    assert fetched.hello.name == "test-host"


def test_host_supports_codex_side_chat_by_capability() -> None:
    """The gate refuses only a connected host that didn't advertise the capability.

    A newer build advertises ``CAP_CODEX_SIDE_CHAT``; an older host omits it
    (empty capabilities) and is gated out. An offline/unknown host fails OPEN so
    a host we can't see isn't wrongly declared too old.
    """
    registry = HostRegistry()

    def hello_caps(caps: list[str]) -> HostHelloFrame:
        return HostHelloFrame(
            version="0.1.0", frame_protocol_version=1, name="h", capabilities=caps
        )

    registry.register("host_new", FakeWebSocket(), hello_caps([CAP_CODEX_SIDE_CHAT]), owner="a")
    registry.register("host_old", FakeWebSocket(), hello_caps([]), owner="a")

    assert registry.host_supports_codex_side_chat("host_new") is True
    assert registry.host_supports_codex_side_chat("host_old") is False
    # Fail-open: an unknown/offline host isn't declared too old.
    assert registry.host_supports_codex_side_chat("host_absent") is True
    # Each token is gated on its own.
    assert registry.host_may_support("host_new", CAP_CODEX_PLAN_AT_LAUNCH) is False
    assert registry.host_may_support("host_absent", CAP_CODEX_PLAN_AT_LAUNCH) is True


def test_interactive_shells_survive_disconnect() -> None:
    """A runner can outlive its host tunnel without losing the shell snapshot."""
    registry = HostRegistry()
    hello = _make_hello()
    hello.interactive_shells = ["zsh", "invalid", "zsh", "bash"]
    registry.register("host_shells", FakeWebSocket(), hello, owner="alice")
    registry.deregister("host_shells")

    assert registry.interactive_shells("host_shells") == ["zsh", "bash"]


def test_reconnect_without_shell_inventory_clears_snapshot() -> None:
    """An older reconnecting host cannot retain a newer host's inventory."""
    registry = HostRegistry()
    hello = _make_hello()
    hello.interactive_shells = ["zsh", "bash"]
    registry.register("host_shells", FakeWebSocket(), hello, owner="alice")

    registry.register("host_shells", FakeWebSocket(), _make_hello(), owner="alice")

    assert registry.interactive_shells("host_shells") is None


def test_deregister() -> None:
    """
    Verify that deregister removes the host from the registry.

    If get() still returns the connection after deregister(), the
    pop() call is missing or targeting the wrong key.
    """
    registry = HostRegistry()
    registry.register("host_bbb", FakeWebSocket(), _make_hello(), owner="bob")
    registry.deregister("host_bbb")

    assert registry.get("host_bbb") is None


def test_deregister_poisons_outbound_queue() -> None:
    """
    Verify that deregister ends the sender loop via the None sentinel,
    the same way register does when it replaces a stale connection.

    Without it the route handler's loops keep running on a connection
    no lookup can find: the ping loop heart-beats the host row online
    while every get() reports it offline, so a wake driven off the
    durable row waits for a reconnect the host was never told to make.
    """
    registry = HostRegistry()
    conn = registry.register("host_poison", FakeWebSocket(), _make_hello(), owner="bob")

    assert registry.deregister("host_poison") is True
    assert conn.outbound_queue.get_nowait() is None


def test_deregister_fails_pending_import_streams() -> None:
    """Deregistering fails in-flight import streams instead of leaving them to
    wait out their 60s per-frame timeout on a tunnel that can never answer."""
    registry = HostRegistry()
    conn = registry.register("host_imp", FakeWebSocket(), _make_hello(), owner="bob")
    queue: asyncio.Queue[tuple[str, dict[str, object]]] = asyncio.Queue()
    conn.pending_import_local["req_1"] = queue

    assert registry.deregister("host_imp") is True

    # A terminal marker, not a failed "done": the import reports the disconnect.
    kind, _data = queue.get_nowait()
    assert kind == "disconnected"
    assert conn.pending_import_local == {}


def test_register_replacement_fails_stale_pending_import_streams() -> None:
    """A reconnect fails the replaced connection's import streams: the new
    tunnel has no context for them, so no frame will ever land on their queues."""
    registry = HostRegistry()
    old = registry.register("host_imp2", FakeWebSocket(), _make_hello(), owner="bob")
    queue: asyncio.Queue[tuple[str, dict[str, object]]] = asyncio.Queue()
    old.pending_import_local["req_1"] = queue

    registry.register("host_imp2", FakeWebSocket(), _make_hello(), owner="bob")

    kind, _data = queue.get_nowait()
    assert kind == "disconnected"


async def test_deregister_fails_inventory_waiters_and_ignores_settled_futures() -> None:
    """A dropped host settles live inventory requests without invalid future writes."""
    registry = HostRegistry()
    conn = registry.register("host_inventory", FakeWebSocket(), _make_hello(), owner="bob")
    loop = asyncio.get_running_loop()
    live_skills = loop.create_future()
    live_mcp = loop.create_future()
    live_enabled = loop.create_future()
    cancelled_skills = loop.create_future()
    cancelled_skills.cancel()
    completed_mcp = loop.create_future()
    completed_mcp.set_result(None)
    completed_enabled = loop.create_future()
    completed_enabled.set_result(None)
    live_create, live_remove, live_list = (loop.create_future() for _ in range(3))
    conn.pending_skills.update({"live": live_skills, "cancelled": cancelled_skills})
    conn.pending_mcp_servers.update({"live": live_mcp, "completed": completed_mcp})
    conn.pending_mcp_server_enabled.update({"live": live_enabled, "completed": completed_enabled})
    conn.pending_create_worktrees["live"] = live_create
    conn.pending_remove_worktrees["live"] = live_remove
    conn.pending_list_worktrees["live"] = live_list

    assert registry.deregister(conn.host_id) is True

    for future in (live_skills, live_mcp, live_enabled, live_create, live_remove, live_list):
        with pytest.raises(ConnectionError, match="disconnected"):
            future.result()
    assert cancelled_skills.cancelled()
    assert completed_mcp.result() is None
    assert completed_enabled.result() is None
    assert conn.pending_skills == {}
    assert conn.pending_mcp_servers == {}
    assert conn.pending_mcp_server_enabled == {}
    assert conn.pending_create_worktrees == {}
    assert conn.pending_remove_worktrees == {}
    assert conn.pending_list_worktrees == {}


async def test_replacement_only_fails_old_inventory_waiters() -> None:
    """A reconnect cannot settle pending requests belonging to the new generation."""
    registry = HostRegistry()
    old = registry.register("host_inventory_replace", FakeWebSocket(), _make_hello(), owner="bob")
    loop = asyncio.get_running_loop()
    old_skills = loop.create_future()
    old_mcp = loop.create_future()
    old_enabled = loop.create_future()
    old_create_worktree = loop.create_future()
    old.pending_skills["old"] = old_skills
    old.pending_mcp_servers["old"] = old_mcp
    old.pending_mcp_server_enabled["old"] = old_enabled
    old.pending_create_worktrees["old"] = old_create_worktree

    new = registry.register("host_inventory_replace", FakeWebSocket(), _make_hello(), owner="bob")

    for future in (old_skills, old_mcp, old_enabled, old_create_worktree):
        with pytest.raises(ConnectionError, match="disconnected"):
            future.result()
    assert old.pending_skills == {}
    assert old.pending_mcp_servers == {}
    assert old.pending_mcp_server_enabled == {}
    assert old.pending_create_worktrees == {}

    new_skills = loop.create_future()
    new_mcp = loop.create_future()
    new_enabled = loop.create_future()
    new.pending_skills["new"] = new_skills
    new.pending_mcp_servers["new"] = new_mcp
    new.pending_mcp_server_enabled["new"] = new_enabled
    assert registry.deregister(new.host_id, conn=old) is False
    assert not new_skills.done()
    assert not new_mcp.done()
    assert not new_enabled.done()
    new_skills.cancel()
    new_mcp.cancel()
    new_enabled.cancel()


async def test_inventory_waiters_on_closed_owner_loop_are_ignored() -> None:
    """Closing an owner loop during teardown leaves no callback to schedule."""
    registry = HostRegistry()
    conn = registry.register("host_inventory_closed", FakeWebSocket(), _make_hello(), owner="bob")
    owner_loop = asyncio.new_event_loop()
    closed_skills = owner_loop.create_future()
    closed_mcp = owner_loop.create_future()
    closed_enabled = owner_loop.create_future()
    owner_loop.close()
    conn.pending_skills["closed"] = closed_skills
    conn.pending_mcp_servers["closed"] = closed_mcp
    conn.pending_mcp_server_enabled["closed"] = closed_enabled

    assert registry.deregister(conn.host_id) is True
    assert conn.pending_skills == {}
    assert conn.pending_mcp_servers == {}
    assert conn.pending_mcp_server_enabled == {}
    closed_skills.cancel()
    closed_mcp.cancel()
    closed_enabled.cancel()


def test_deregister_returns_false_for_unknown() -> None:
    """
    Verify that deregister reports whether it removed an entry.

    Callers gate the durable set_offline write on this, so a missing
    host must not read as a successful removal.
    """
    registry = HostRegistry()

    assert registry.deregister("host_nonexistent") is False


def test_deregister_guard_keeps_newer_connection() -> None:
    """
    Verify that a guarded deregister only removes its own generation.

    A superseded route handler reaching its cleanup after a reconnect
    replaced it would otherwise evict the live connection and mark the
    host offline.
    """
    registry = HostRegistry()
    old_conn = registry.register("host_gen", FakeWebSocket(), _make_hello(), owner="bob")
    new_conn = registry.register("host_gen", FakeWebSocket(), _make_hello(), owner="bob")

    assert registry.deregister("host_gen", conn=old_conn) is False
    assert registry.get("host_gen") is new_conn


def test_mark_frame_seen_refreshes_current_connection() -> None:
    """
    Verify that a frame on the live connection refreshes its liveness.

    The ping loop reads last_frame_monotonic to decide whether a host is
    dead, so a real frame must move it forward.
    """
    registry = HostRegistry()
    conn = registry.register("host_seen", FakeWebSocket(), _make_hello(), owner="bob")
    conn.last_frame_at = 0.0
    conn.last_frame_monotonic = 0.0

    assert registry.mark_frame_seen(conn) is True
    assert conn.last_frame_at > 0.0
    assert conn.last_frame_monotonic > 0.0


def test_mark_frame_seen_rejects_superseded_connection() -> None:
    """
    Verify that a frame on a replaced connection does not refresh it.

    Mirrors TunnelRegistry.mark_frame_seen: otherwise a stale handler
    keeps a dead generation looking alive.
    """
    registry = HostRegistry()
    old_conn = registry.register("host_stale", FakeWebSocket(), _make_hello(), owner="bob")
    registry.register("host_stale", FakeWebSocket(), _make_hello(), owner="bob")
    old_conn.last_frame_at = 0.0

    assert registry.mark_frame_seen(old_conn) is False
    assert old_conn.last_frame_at == 0.0


def test_mark_frame_seen_rejects_deregistered_connection() -> None:
    """
    Verify that a frame arriving after deregistration is ignored.

    The receive loop uses the False return to stop, so cleanup runs
    and the host redials instead of lingering unreachable.
    """
    registry = HostRegistry()
    conn = registry.register("host_gone", FakeWebSocket(), _make_hello(), owner="bob")
    registry.deregister("host_gone")

    assert registry.mark_frame_seen(conn) is False


def test_deregister_noop_for_unknown() -> None:
    """
    Verify that deregister is a no-op for an unknown host_id.

    The disconnect callback may fire for hosts that failed
    registration; it must not raise.
    """
    registry = HostRegistry()
    registry.deregister("host_nonexistent")


def test_online_host_ids() -> None:
    """
    Verify that online_host_ids returns all registered hosts
    and updates after deregister.

    If a deregistered host still appears, the dict pop is broken.
    If a registered host is missing, the dict insert is broken.
    """
    registry = HostRegistry()
    registry.register("host_c1", FakeWebSocket(), _make_hello(), owner="carol")
    registry.register("host_c2", FakeWebSocket(), _make_hello(), owner="carol")

    ids = registry.online_host_ids()
    assert set(ids) == {"host_c1", "host_c2"}

    registry.deregister("host_c1")
    ids = registry.online_host_ids()
    assert ids == ["host_c2"]


def test_register_replaces_stale_connection() -> None:
    """
    Verify that registering the same host_id replaces the old
    connection (newest wins) and poisons the old outbound queue.

    If the old connection isn't replaced, a reconnecting host would
    have two live entries, causing frame routing confusion.
    """
    registry = HostRegistry()
    old_ws = FakeWebSocket()
    old_conn = registry.register("host_ddd", old_ws, _make_hello(), owner="dave")

    new_ws = FakeWebSocket()
    new_conn = registry.register("host_ddd", new_ws, _make_hello(), owner="dave")

    # New connection is the one returned by get().
    assert registry.get("host_ddd") is new_conn
    assert new_conn is not old_conn

    # Old connection's outbound queue was poisoned with None.
    # The None sentinel tells the sender loop to exit.
    poison = old_conn.outbound_queue.get_nowait()
    assert poison is None


@pytest.mark.parametrize(
    (
        "registered_version",
        "connecting_version",
        "connecting_owner",
        "liveness_window_s",
        "silent_s",
        "refused",
    ),
    [
        ("0.24.0", "0.3.0", "dave", None, 0.0, True),
        ("0.24.0", "0.24.0.dev20261123", "dave", None, 0.0, True),
        ("0.24.0", "0.24.0", "dave", None, 0.0, False),
        ("0.3.0", "0.24.0", "dave", None, 0.0, False),
        ("0.24.0", "0.3.0", "dave", None, 91.0, False),
        ("0.24.0", "0.3.0", "erin", None, 0.0, False),
        ("0.24.0", "not-a-version", "dave", None, 0.0, False),
        # The connection's own ping window, not the caller's current cadence, decides.
        ("0.24.0", "0.3.0", "dave", 180.0, 100.0, True),
        ("0.24.0", "0.3.0", "dave", 180.0, 181.0, False),
        ("0.24.0", "0.3.0", "dave", 30.0, 60.0, False),
    ],
    ids=[
        "older-refused",
        "dev-build-of-same-release-refused",
        "same-version-replaces",
        "newer-replaces",
        "silent-incumbent-replaced",
        "other-owner-not-matched",
        "unparsable-version-replaces",
        "own-window-outlasts-a-cadence-cut",
        "own-window-past",
        "own-narrower-window-decides",
    ],
)
def test_live_newer_duplicate_only_matches_live_newer_same_owner_host(
    registered_version: str,
    connecting_version: str,
    connecting_owner: str,
    liveness_window_s: float | None,
    silent_s: float,
    refused: bool,
) -> None:
    """Only a live, strictly newer connection of the same owner blocks a reconnect."""
    registry = HostRegistry()
    registered = registry.register(
        "host_ddd", FakeWebSocket(), _make_hello(version=registered_version), owner="dave"
    )
    registered.liveness_window_s = liveness_window_s
    registered.last_frame_monotonic -= silent_s

    newer = registry.live_newer_duplicate(
        "host_ddd",
        _make_hello(version=connecting_version),
        connecting_owner,
        max_silence_s=90.0,
    )

    assert newer is (registered if refused else None)


def test_send_text_enqueues_frame() -> None:
    """
    Verify that send_text puts the frame on the connection's
    outbound queue.

    If the frame doesn't appear in the queue, the sender loop
    would never transmit it and the host would never receive the
    launch request.
    """
    registry = HostRegistry()
    ws = FakeWebSocket()
    conn = registry.register("host_eee", ws, _make_hello(), owner="eve")

    registry.send_text(conn, '{"kind": "host.launch_runner"}')

    # Frame should be on the outbound queue.
    frame = conn.outbound_queue.get_nowait()
    assert frame is not None
    assert frame.data == '{"kind": "host.launch_runner"}'
    assert conn.diagnostics.snapshot()["outbound_queue_depth"] == 1


def test_send_text_raises_if_connection_replaced() -> None:
    """
    Verify that send_text raises ConnectionError if the connection
    was replaced by a newer one.

    Without this guard, a stale reference could enqueue frames on
    a dead connection's queue, which would never be drained.
    """
    registry = HostRegistry()
    old_conn = registry.register("host_fff", FakeWebSocket(), _make_hello(), owner="frank")
    registry.register("host_fff", FakeWebSocket(), _make_hello(), owner="frank")

    with pytest.raises(ConnectionError, match="connection was replaced"):
        registry.send_text(old_conn, '{"kind": "test"}')


def test_get_returns_none_for_unknown() -> None:
    """
    Verify that get() returns None for a host that was never
    registered.
    """
    registry = HostRegistry()
    assert registry.get("host_nonexistent") is None


def test_same_host_id_isolated_across_workspaces() -> None:
    """
    The same stable host_id connecting to two workspaces is tracked as
    two independent connections — neither evicts the other.

    A laptop's config.yaml host_id is stable, so a multi-workspace user
    presents the same id to workspace A and workspace B. Keyed on
    host_id alone, the second connect would poison the first's outbound
    queue and ``send_text`` would route workspace A's frames to
    workspace B's tunnel. Keyed on (workspace_id, host_id) — mirroring
    the hosts-table PK — both stay live and isolated.
    """
    registry = HostRegistry()
    host_id = "00112233445566778899aabbccddeeff"

    with workspace_scope(111):
        conn_a = registry.register(host_id, FakeWebSocket(), _make_hello(), owner="alice")
    with workspace_scope(222):
        conn_b = registry.register(host_id, FakeWebSocket(), _make_hello(), owner="alice")

    # Distinct connections, neither evicted.
    assert conn_a is not conn_b
    assert conn_a.workspace_id == 111
    assert conn_b.workspace_id == 222
    with workspace_scope(111):
        assert registry.get(host_id) is conn_a
    with workspace_scope(222):
        assert registry.get(host_id) is conn_b

    # Workspace B's connect did NOT poison workspace A's outbound queue.
    assert conn_a.outbound_queue.empty()

    # send_text routes to the right workspace's tunnel (no "replaced" error).
    registry.send_text(conn_a, "a")
    registry.send_text(conn_b, "b")
    assert conn_a.outbound_queue.get_nowait().data == "a"
    assert conn_b.outbound_queue.get_nowait().data == "b"

    # Deregister is workspace-scoped: removing A leaves B live.
    with workspace_scope(111):
        registry.deregister(host_id)
        assert registry.get(host_id) is None
    with workspace_scope(222):
        assert registry.get(host_id) is conn_b


def test_online_host_ids_scoped_to_workspace() -> None:
    """
    online_host_ids returns only the requesting workspace's hosts, so
    one tenant never sees another's connected host ids.
    """
    registry = HostRegistry()
    with workspace_scope(111):
        registry.register("host_a", FakeWebSocket(), _make_hello(), owner="alice")
    with workspace_scope(222):
        registry.register("host_b", FakeWebSocket(), _make_hello(), owner="bob")

    with workspace_scope(111):
        assert registry.online_host_ids() == ["host_a"]
    with workspace_scope(222):
        assert registry.online_host_ids() == ["host_b"]


# ── RunnerExitReports ───────────────────────────────────


def test_exit_reports_record_and_get_visible_for_owner() -> None:
    """
    A recorded exit report is readable by the owner with its exact
    error text.

    The error message is the entire diagnostic value of the report —
    if it comes back mangled or None, the waiting client falls back
    to the blind 60s timeout this feature removes.
    """
    reports = RunnerExitReports()
    reports.record("runner_abc", "runner process exited with code 1", "alice")

    assert reports.get_visible("runner_abc", "alice") == ("runner process exited with code 1")


def test_exit_reports_hidden_from_other_users() -> None:
    """
    Another user's report reads as None (W6-2 posture).

    The report's log tail can contain agent output, so a non-owner
    must see nothing — the same "reveal nothing about other users'
    runners" rule the status endpoint applies to ``online``.
    """
    reports = RunnerExitReports()
    reports.record("runner_abc", "runner process exited with code 1", "alice")

    assert reports.get_visible("runner_abc", "bob") is None


def test_exit_reports_visible_when_auth_disabled() -> None:
    """
    With auth disabled on both sides (owner None, user None) the
    report is readable — single-user/local mode must not lose the
    diagnostic.
    """
    reports = RunnerExitReports()
    reports.record("runner_abc", "runner process exited with code 1", None)

    assert reports.get_visible("runner_abc", None) == ("runner process exited with code 1")


def test_exit_reports_missing_runner_returns_none() -> None:
    """
    An unknown runner id reads as None — the status endpoint then
    omits the ``error`` field rather than inventing one.
    """
    reports = RunnerExitReports()
    assert reports.get_visible("runner_never_reported", "alice") is None


def test_exit_reports_get_is_unscoped() -> None:
    """
    The unscoped ``get`` returns the error regardless of owner.

    Used by the session snapshot, which has already authorized access
    by session permission — the report is that session's own runner, so
    no owner re-check is needed (unlike the auth-less status endpoint,
    which must use ``get_visible``). If ``get`` ever started scoping by
    owner, the snapshot would silently drop the error for shared
    sessions viewed by a non-owner.
    """
    reports = RunnerExitReports()
    reports.record("runner_abc", "runner process exited with code 1", "alice")

    assert reports.get("runner_abc") == "runner process exited with code 1"
    # Missing runner still reads None (snapshot then leaves last_task_error unset).
    assert reports.get("runner_unknown") is None


def test_gateway_inference_is_reported_not_persisted() -> None:
    """The map a host reports is held per host id and survives a tunnel flap.

    Nothing about gateway backing reaches the database, so the registry is the
    only place a routing decision can read it. A host that disconnects keeps its
    last report (a flap must not blank a known answer); a fresh registry — a
    restarted server — knows nothing until the host reconnects and re-reports.
    """
    bare = "0f1e2d3c4b5a69788796a5b4c3d2e1f0"  # pragma: allowlist secret
    registry = HostRegistry()
    assert registry.gateway_inference(bare) is None

    registry.register(bare, FakeWebSocket(), _make_hello(), owner="alice")
    registry.record_gateway_inference(bare, {"claude-native": True, "codex": False})
    assert registry.gateway_inference(bare) == {"claude-native": True, "codex": False}
    # Any accepted spelling of the id reads the same entry.
    assert registry.gateway_inference(f"host_{bare}") == {
        "claude-native": True,
        "codex": False,
    }

    registry.deregister(bare)
    assert registry.gateway_inference(bare) == {"claude-native": True, "codex": False}

    # A host that cannot evaluate the map at all reports None, which is unknown
    # — not "nothing is gateway-backed".
    registry.record_gateway_inference(bare, None)
    assert registry.gateway_inference(bare) is None

    assert HostRegistry().gateway_inference(bare) is None


def test_gateway_inference_returns_a_copy() -> None:
    """A caller mutating the returned map cannot corrupt the registry's copy."""
    bare = "11223344556677889900aabbccddeeff"  # pragma: allowlist secret
    registry = HostRegistry()
    reported = {"codex": True}
    registry.record_gateway_inference(bare, reported)

    reported["codex"] = False
    read = registry.gateway_inference(bare)
    assert read == {"codex": True}
    assert read is not None
    read["codex"] = False
    assert registry.gateway_inference(bare) == {"codex": True}


def test_legacy_prefixed_id_resolves_to_bare_registration() -> None:
    """
    Every ``uuid_to_bytes``-accepted spelling of a host id must key
    the same registry entry (regression: #2740).

    The tunnel route registers under the bare-hex form, but
    pre-migration clients still send ``host_<hex>`` in REST paths.
    Before the fix, ``get`` was exact-string: launches 409'd "host
    is offline" while ``GET /v1/hosts`` (DB-normalized) reported the
    host online.
    """
    bare = "00112233445566778899aabbccddeeff"  # pragma: allowlist secret
    prefixed = f"host_{bare}"
    dashed = str(uuid.UUID(bare))

    registry = HostRegistry()
    conn = registry.register(bare, FakeWebSocket(), _make_hello(), owner="alice")

    assert registry.get(prefixed) is conn
    assert registry.get(dashed) is conn

    # Registering under a legacy spelling replaces the same entry, and
    # the stored connection carries the canonical id (send_text's
    # replaced-connection check keys on conn.host_id).
    replacement = registry.register(prefixed, FakeWebSocket(), _make_hello(), owner="alice")
    assert replacement.host_id == bare
    assert registry.get(bare) is replacement

    # Deregistering by any spelling removes the entry.
    registry.deregister(prefixed)
    assert registry.get(bare) is None


def test_mcp_launch_activation_defaults_closed_and_reads_gate_per_launch():
    from omnigent.server.feature_flags import Feature, FeatureFlags

    assert HostRegistry().mcp_disabled_servers_active_harnesses() is None
    gates = iter([True, False])
    registry = HostRegistry(
        mcp_disabled_servers=lambda: next(gates),
        feature_flags=FeatureFlags(frozenset(Feature)),
    )
    assert registry.mcp_disabled_servers_active_harnesses() == ["claude", "codex"]
    assert registry.mcp_disabled_servers_active_harnesses() is None
    # Exhausting the callable also fails closed.
    assert registry.mcp_disabled_servers_active_harnesses() is None


def test_thinking_summaries_launch_field_follows_the_resolver():
    conv = SimpleNamespace(id="conv_1")
    registry = HostRegistry()
    # Without a settings store the field is omitted, as on an older server.
    assert registry.thinking_summaries(conv) is None

    registry.thinking_summaries_resolver = lambda _conv: True
    assert registry.thinking_summaries(conv) is True
    registry.thinking_summaries_resolver = lambda _conv: False
    assert registry.thinking_summaries(conv) is None


def test_thinking_summaries_read_failure_launches_with_the_setting_off(caplog):
    def broken(_conv):
        raise RuntimeError("database is locked")

    registry = HostRegistry()
    registry.thinking_summaries_resolver = broken

    with caplog.at_level("WARNING"):
        assert registry.thinking_summaries(SimpleNamespace(id="conv_1")) is None
    assert "thinking summaries setting for session conv_1" in caplog.text


def test_host_capabilities_are_normalized_and_cleared_on_reconnect() -> None:
    """Reported tags are cleaned; a reconnect without a report forgets them."""
    registry = HostRegistry()
    hello = _make_hello()
    hello.host_capabilities = ["tool:xcode", "BAD", "tool:xcode", "os:macos"]
    registry.register("host_caps", FakeWebSocket(), hello, owner="alice")

    assert registry.host_capabilities("host_caps") == ["os:macos", "tool:xcode"]
    registry.register("host_caps", FakeWebSocket(), _make_hello(), owner="alice")
    assert registry.host_capabilities("host_caps") is None


def test_host_capabilities_are_cleared_on_deregister() -> None:
    """A disconnected host reports no capabilities, not its last connection's tags."""
    registry = HostRegistry()
    hello = _make_hello()
    hello.host_capabilities = ["os:macos"]
    registry.register("host_caps", FakeWebSocket(), hello, owner="alice")
    assert registry.host_capabilities("host_caps") == ["os:macos"]

    assert registry.deregister("host_caps") is True

    assert registry.host_capabilities("host_caps") is None


def test_host_placement_defaults_normalizes_and_clears() -> None:
    """Unknown placement reads as auto; deregister forgets the report."""
    registry = HostRegistry()
    assert registry.host_placement("host_p") == HostPlacement("auto", None, None)
    hello = _make_hello()
    hello.placement, hello.max_load, hello.max_running_sessions = "manual", 4.0, 2
    registry.register("host_p", FakeWebSocket(), hello, owner="alice")
    assert registry.host_placement("host_p") == HostPlacement("manual", 4.0, 2)

    odd = _make_hello()
    odd.placement = "sometimes"
    registry.register("host_p", FakeWebSocket(), odd, owner="alice")
    assert registry.host_placement("host_p") == HostPlacement("auto", None, None)

    assert registry.deregister("host_p") is True
    assert registry.host_placement("host_p") == HostPlacement("auto", None, None)


def test_voice_capable_hosts_enforces_workspace_availability_owner_and_priority() -> None:
    """Voice lookup enforces workspace, probed True state, owner, and non-managed order."""
    from omnigent.host.frames import CAP_VOICE_CONVERSATION
    from omnigent.server.host_registry import RESERVED_USER_LOCAL

    registry = HostRegistry()

    def _voice_hello(voice_available: bool | None) -> HostHelloFrame:
        hello = _make_hello()
        hello.capabilities = [CAP_VOICE_CONVERSATION]
        hello.voice_available = voice_available
        return hello

    # Workspace isolation + voice_available=True guard (None/False excluded).
    ws_a = registry.register(
        "host_ws_a",
        FakeWebSocket(),
        _voice_hello(True),
        owner="alice",
        workspace_id="ws-a",
    )
    ws_b = registry.register(
        "host_ws_b",
        FakeWebSocket(),
        _voice_hello(True),
        owner="alice",
        workspace_id="ws-b",
    )
    unprobed = registry.register(
        "host_unprobed",
        FakeWebSocket(),
        _voice_hello(None),
        owner="alice",
        workspace_id="ws-a",
    )
    unavailable = registry.register(
        "host_false",
        FakeWebSocket(),
        _voice_hello(False),
        owner="alice",
        workspace_id="ws-a",
    )
    managed = registry.register(
        "host_managed",
        FakeWebSocket(),
        _voice_hello(True),
        owner="alice",
        workspace_id="ws-a",
        registered_with_managed_token=True,
    )
    ws_a.last_frame_monotonic = 100.0
    managed.last_frame_monotonic = 200.0
    ws_b.last_frame_monotonic = 300.0
    unprobed.last_frame_monotonic = 400.0
    unavailable.last_frame_monotonic = 500.0

    ws_a_hosts = registry.voice_capable_hosts_for_user(
        "alice", auth_enabled=True, workspace_id="ws-a"
    )
    assert [c.host_id for c in ws_a_hosts] == ["host_ws_a", "host_managed"]
    # Explicit preferred_host_id still wins over non-managed ranking.
    preferred_managed = registry.voice_capable_hosts_for_user(
        "alice",
        auth_enabled=True,
        preferred_host_id="host_managed",
        workspace_id="ws-a",
    )
    assert [c.host_id for c in preferred_managed] == ["host_managed", "host_ws_a"]

    # Auth-disabled mode returns local/unowned hosts only, never another named owner's host.
    local_registry = HostRegistry()
    local_registry.register(
        "host_local", FakeWebSocket(), _voice_hello(True), owner=RESERVED_USER_LOCAL
    )
    local_registry.register("host_none", FakeWebSocket(), _voice_hello(True), owner=None)
    local_registry.register("host_named", FakeWebSocket(), _voice_hello(True), owner="alice")
    local_hosts = local_registry.voice_capable_hosts_for_user(None, auth_enabled=False)
    assert {c.host_id for c in local_hosts} == {"host_local", "host_none"}


@pytest.mark.asyncio
async def test_voice_rpcs_and_events_fail_on_host_replacement_and_deregister() -> None:
    """Replacing or deregistering a host immediately fails pending voice RPCs and closes calls."""
    loop = asyncio.get_running_loop()
    registry = HostRegistry()

    old_conn = registry.register("host_voice", FakeWebSocket(), _make_hello(), owner="alice")
    start_fut = loop.create_future()
    speak_fut = loop.create_future()
    stop_fut = loop.create_future()
    events_q: asyncio.Queue = asyncio.Queue()
    old_conn.pending_voice_starts["r1"] = start_fut
    old_conn.pending_voice_speaks["r2"] = speak_fut
    old_conn.pending_voice_stops["r3"] = stop_fut
    old_conn.voice_events["v1"] = events_q

    # Registering a replacement connection for the same host_id fails the old connection's calls.
    new_conn = registry.register("host_voice", FakeWebSocket(), _make_hello(), owner="alice")
    for fut in (start_fut, speak_fut, stop_fut):
        assert fut.done()
        with pytest.raises(ConnectionError):
            fut.result()
    closed_event = events_q.get_nowait()
    assert closed_event.voice_id == "v1"
    assert closed_event.event == "closed"
    assert closed_event.reason == "host 'host_voice' disconnected"

    # Deregistering the active connection does the same.
    start_fut2 = loop.create_future()
    events_q2: asyncio.Queue = asyncio.Queue()
    new_conn.pending_voice_starts["r4"] = start_fut2
    new_conn.voice_events["v2"] = events_q2
    assert registry.deregister("host_voice", conn=new_conn) is True
    assert start_fut2.done()
    with pytest.raises(ConnectionError):
        start_fut2.result()
    closed_event2 = events_q2.get_nowait()
    assert closed_event2.voice_id == "v2"
    assert closed_event2.event == "closed"


@pytest.mark.parametrize(
    ("checks_enabled", "saved", "refused"),
    [(False, "g1", False), (False, None, False), (True, "g1", True), (False, "g2", True)],
    ids=["sso-saved-generation", "sso-none", "accounts", "other-registration"],
)
def test_send_text_to_host_connected_without_generation(
    checks_enabled: bool, saved: str | None, refused: bool
) -> None:
    """A host connected over SSO has no generation; only accounts mode reads that as revoked."""
    from omnigent.db.account_authority import account_authority_scope, account_checks_scope
    from omnigent.server.host_registry import host_owner_scope

    registry = HostRegistry()
    conn = registry.register("host_ggg", FakeWebSocket(), _make_hello(), owner="alice")
    if saved == "g2":
        conn.account_generation = "g1"
    with (
        account_checks_scope(checks_enabled),
        account_authority_scope("alice", saved),
        host_owner_scope("alice", saved),
    ):
        if refused:
            with pytest.raises(ConnectionError, match="account ownership changed"):
                registry.send_text(conn, "{}")
        else:
            registry.send_text(conn, "{}")
            assert conn.outbound_queue.get_nowait().data == "{}"


async def test_registration_signal_is_set_when_the_host_registers() -> None:
    """A subscriber sees the registration and is released when it leaves."""
    registry = HostRegistry()
    with registry.registration_signal("host_wait") as registered:
        registry.register("host_wait", FakeWebSocket(), _make_hello(), owner="alice")
        await asyncio.wait_for(registered.wait(), timeout=1.0)
    assert registry._registration_waiters == {}


async def test_registration_signal_ignores_other_hosts() -> None:
    """Another host's registration does not set the signal."""
    registry = HostRegistry()
    with registry.registration_signal("host_wait") as registered:
        registry.register("host_other", FakeWebSocket(), _make_hello(), owner="alice")
        await asyncio.sleep(0)
        assert not registered.is_set()
    assert registry._registration_waiters == {}
