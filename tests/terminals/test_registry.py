"""
Unit tests for :class:`omnigent.terminals.TerminalRegistry`.

Covers the registry's lifecycle invariants directly, without going
through the ``sys_terminal_*`` tools. The tools are tested separately
in ``tests/tools/builtins/test_sys_terminal.py``; these tests pin
down the registry's contract so a future tool refactor can't
silently regress the lifecycle.

All tests that need a running tmux are skipped when tmux is missing.
A handful of pure-bookkeeping tests (close/cleanup of unknown ids,
empty list, active_conversation_ids) run regardless.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import threading
import time
from collections.abc import AsyncIterator
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec, TerminalEnvSpec
from omnigent.inner.terminal import TerminalCreateResult, TerminalInstance
from omnigent.terminals import TerminalRegistry
from omnigent.terminals import registry as registry_mod
from omnigent.terminals.registry import TerminalListEntry, conversation_link_for_id

# ── Pure bookkeeping (no tmux) ────────────────────────────────


def test_active_conversation_ids_empty_on_fresh_registry() -> None:
    """
    A freshly-constructed registry reports no active conversations.

    What breaks if this fails: shutdown/cleanup paths that iterate
    ``active_conversation_ids()`` would surprise themselves with
    state from prior runs (registry is supposed to be a clean
    singleton at startup).
    """
    reg = TerminalRegistry()
    assert reg.active_conversation_ids() == []


def test_get_returns_none_for_unknown_triple() -> None:
    """
    ``get`` is total — never raises for unknown ids. Returns
    ``None`` so callers can use it as a presence check.
    """
    reg = TerminalRegistry()
    assert reg.get("conv_nope", "bash", "s1") is None


def test_list_for_conversation_returns_empty_for_unknown_id() -> None:
    """
    Listing a conversation that never registered terminals must
    return ``[]`` (not raise, not return ``None``). The
    ``sys_terminal_list`` tool serializes the result as JSON; an
    empty list keeps the LLM-facing shape stable.
    """
    reg = TerminalRegistry()
    assert reg.list_for_conversation("conv_nope") == []


def test_conversation_link_for_id_uses_relative_path_by_default() -> None:
    """
    Conversation links stay relative when no Omnigent origin is known.

    This is the embedded/test-runner fallback: there is no stable
    hostname to show in the tmux status bar, but the path still points
    at the conversation route when rendered by the Omnigent web UI.
    """
    assert conversation_link_for_id("conv with/slash") == "/c/conv%20with%2Fslash"


def test_conversation_link_for_id_uses_base_url_when_provided() -> None:
    """
    Conversation links include the hostname when the runner knows one.

    This pins the out-of-process runner path: ``RUNNER_SERVER_URL`` is
    threaded into :class:`TerminalRegistry`, so managed tmux status bars
    show a complete URL instead of only ``/c/<id>``.
    """
    assert (
        conversation_link_for_id(
            "conv with/slash",
            base_url="http://127.0.0.1:8000/",
        )
        == "http://127.0.0.1:8000/c/conv%20with%2Fslash"
    )


def test_conversation_link_for_id_maps_workspace_hosted_server_to_ui_mount(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Workspace-hosted runners link to the SPA mount, not the API mount.

    The runner threads ``RUNNER_SERVER_URL`` — the API proxy base
    (``/api/2.0/omnigent``) — into the registry. A naive
    ``{base}/c/<id>`` would put the JSON API path in the tmux status
    bar; the link must instead land on the ``/omnigent`` SPA mount and
    carry the ``?o=<org>`` selector ``omnigent login`` recorded, exactly
    like the CLI's ``Web UI:`` line. Pins parity with
    :func:`omnigent.conversation_browser.conversation_url`.

    :param tmp_path: Pytest tmp dir for the stubbed auth-token file.
    :param monkeypatch: Pytest monkeypatch fixture.
    """
    from omnigent.cli_auth import store_databricks_auth

    monkeypatch.setattr(
        "omnigent.cli_auth._token_file_path",
        lambda: tmp_path / "auth_tokens.json",
    )
    server = "https://example.databricks.com/api/2.0/omnigent"
    store_databricks_auth(
        server,
        "https://example.databricks.com",
        org_id="2850744067564480",
    )

    assert (
        conversation_link_for_id("conv_abc123", base_url=server)
        == "https://example.databricks.com/omnigent/c/conv_abc123?o=2850744067564480"
    )


async def test_close_unknown_triple_returns_false() -> None:
    """
    Closing a never-launched (or already-closed) terminal returns
    ``False`` and does not raise. Idempotent close is the
    contract — workflow finally-blocks and LLM-driven cleanup
    both depend on it.
    """
    reg = TerminalRegistry()
    assert await reg.close("conv_nope", "bash", "s1") is False


async def test_cleanup_conversation_unknown_id_is_noop() -> None:
    """
    ``cleanup_conversation`` on an id with no terminals must
    return without raising — workflow finally-blocks always
    fire, even when the workflow never launched a terminal.
    """
    reg = TerminalRegistry()
    # Should not raise.
    await reg.cleanup_conversation("conv_nope")


async def test_shutdown_on_empty_registry_is_noop() -> None:
    """Shutdown of an empty registry is a no-op."""
    reg = TerminalRegistry()
    await reg.shutdown()
    assert reg.active_conversation_ids() == []


async def test_close_expected_leaves_a_successor_on_the_same_key_running(
    tmp_path: Path,
) -> None:
    """
    ``close(expected=...)`` retracts only the instance it was given.

    A creator whose work was superseded may try to retract the terminal it
    published after the key has already been reassigned to a successor built
    for the current agent. Closing by key alone would terminate that
    successor — a live terminal belonging to the session's current agent.
    Passing the original instance as *expected* makes the removal a
    compare-and-close, so the successor survives.
    """

    class _RecordingTerminal(TerminalInstance):
        closed: bool = False

        async def close(self) -> None:
            self.closed = True
            self.running = False

    reg = TerminalRegistry()
    superseded = _RecordingTerminal(
        name="claude",
        session_key="main",
        socket_path=tmp_path / "old.sock",
        private_dir=tmp_path / "old",
        running=True,
    )
    successor = _RecordingTerminal(
        name="claude",
        session_key="main",
        socket_path=tmp_path / "new.sock",
        private_dir=tmp_path / "new",
        running=True,
    )
    # The successor now occupies the key the superseded creator published to.
    reg._by_conversation["conv_close_expected_successor"] = {("claude", "main"): successor}
    reg._instance_locks[("conv_close_expected_successor", "claude", "main")] = threading.Lock()

    closed = await reg.close(
        "conv_close_expected_successor", "claude", "main", expected=superseded
    )

    assert closed is False, "compare-and-close must report that nothing was closed"
    assert successor.closed is False, (
        "the successor terminal belonging to the session's current agent must "
        "still be running — closing by key alone would have terminated it"
    )
    assert reg.get("conv_close_expected_successor", "claude", "main") is successor, (
        "the successor must remain registered under its key"
    )


async def test_close_expected_closes_its_own_instance(tmp_path: Path) -> None:
    """``close(expected=...)`` still closes when the key holds that instance."""

    class _RecordingTerminal(TerminalInstance):
        closed: bool = False

        async def close(self) -> None:
            self.closed = True
            self.running = False

    reg = TerminalRegistry()
    mine = _RecordingTerminal(
        name="claude",
        session_key="main",
        socket_path=tmp_path / "mine.sock",
        private_dir=tmp_path / "mine",
        running=True,
    )
    reg._by_conversation["conv_close_expected_own"] = {("claude", "main"): mine}
    reg._instance_locks[("conv_close_expected_own", "claude", "main")] = threading.Lock()

    closed = await reg.close("conv_close_expected_own", "claude", "main", expected=mine)

    assert closed is True
    assert mine.closed is True
    assert reg.get("conv_close_expected_own", "claude", "main") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("initially_running", [True, False], ids=["stale-liveness", "stale-error"])
@pytest.mark.parametrize("publish_replacement", [False, True], ids=["gone-target", "replacement"])
async def test_launch_replaces_stale_running_entry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    initially_running: bool,
    publish_replacement: bool,
) -> None:
    """Stale cache cleanup closes only the entry whose state was observed."""

    class _FlagTerminal(TerminalInstance):
        """Terminal instance whose liveness is controlled by a flag."""

        alive: bool = True
        closed: bool = False

        async def launch(self, *, cwd: Path | None = None) -> None:
            del cwd
            self.running = True

        async def is_alive(self) -> bool:
            if not self.alive:
                self.running = False
            return self.alive

        async def close(self) -> None:
            self.closed = True
            self.running = False

    reg = TerminalRegistry()
    stale = _FlagTerminal(
        name="shell",
        session_key="s1",
        socket_path=tmp_path / "stale.sock",
        private_dir=tmp_path / "stale",
        running=initially_running,
    )
    stale.alive = False
    created = _FlagTerminal(
        name="shell",
        session_key="s1",
        socket_path=tmp_path / "created.sock",
        private_dir=tmp_path / "created",
        running=False,
    )
    reg._by_conversation["conv_x"] = {("shell", "s1"): stale}
    reg._instance_locks[("conv_x", "shell", "s1")] = threading.Lock()

    def _fake_create_terminal_instance(*_args: object, **_kwargs: object) -> TerminalCreateResult:
        return TerminalCreateResult(instance=created, cwd=tmp_path)

    monkeypatch.setattr(registry_mod, "create_terminal_instance", _fake_create_terminal_instance)
    replacement = _FlagTerminal(
        name="shell",
        session_key="s1",
        socket_path=tmp_path / "replacement.sock",
        private_dir=tmp_path / "replacement",
        running=True,
    )
    replacement_lock = threading.Lock()
    original_close = reg.close

    async def close_after_replacement(
        conversation_id: str,
        terminal_name: str,
        session_key: str,
        *,
        expected: TerminalInstance | None = None,
    ) -> bool:
        if publish_replacement:
            # Another launcher takes the slot after the stale entry was read.
            with reg._lock:
                reg._by_conversation[conversation_id][(terminal_name, session_key)] = replacement
                reg._instance_locks[(conversation_id, terminal_name, session_key)] = (
                    replacement_lock
                )
        return await original_close(conversation_id, terminal_name, session_key, expected=expected)

    monkeypatch.setattr(reg, "close", close_after_replacement)
    result = await reg.launch(
        "conv_x",
        "shell",
        "s1",
        TerminalEnvSpec(command="bash"),
    )

    if publish_replacement:
        assert result is replacement
        assert replacement.running
        assert not replacement.closed
        assert reg.get_instance_lock("conv_x", "shell", "s1") is replacement_lock
        assert not stale.closed
        assert created.closed
        assert not created.running
    else:
        assert result is created
        assert stale.closed
        assert not stale.running
        assert created.running
        assert not created.closed
    assert reg.get("conv_x", "shell", "s1") is result
    assert created.lifecycle_trace.session_id == "conv_x"


def test_transfer_moves_terminal_without_closing_tmux(tmp_path: Path) -> None:
    """
    Terminal transfer changes ownership without touching the instance.

    This is the load-bearing invariant for native Claude ``/clear``:
    moving ``claude/main`` from the old Omnigent conversation to the fresh
    one must not call ``close()``, because closing kills the tmux pane
    that still contains the live Claude process.
    """
    reg = TerminalRegistry()
    instance = TerminalInstance(
        name="claude",
        session_key="main",
        socket_path=tmp_path / "claude.sock",
        private_dir=tmp_path / "claude",
        running=True,
    )
    lock = threading.Lock()
    reg._by_conversation["conv_old"] = {("claude", "main"): instance}
    reg._instance_locks[("conv_old", "claude", "main")] = lock

    moved = reg.transfer("conv_old", "conv_new", "claude", "main")

    assert moved is True
    assert reg.get("conv_old", "claude", "main") is None
    assert reg.get("conv_new", "claude", "main") is instance
    assert instance.running is True
    assert reg.get_instance_lock("conv_old", "claude", "main") is None
    assert reg.get_instance_lock("conv_new", "claude", "main") is lock
    assert reg.active_conversation_ids() == ["conv_new"]


def test_transfer_rejects_target_collision_without_moving_source(tmp_path: Path) -> None:
    """
    Transfer refuses to overwrite an existing target terminal.

    A collision means two live panes would claim the same
    ``(session, terminal, key)`` resource. The registry must fail loud
    and leave both original owners intact.
    """
    reg = TerminalRegistry()
    source = TerminalInstance(
        name="claude",
        session_key="main",
        socket_path=tmp_path / "source.sock",
        private_dir=tmp_path / "source",
        running=True,
    )
    target = TerminalInstance(
        name="claude",
        session_key="main",
        socket_path=tmp_path / "target.sock",
        private_dir=tmp_path / "target",
        running=True,
    )
    reg._by_conversation["conv_old"] = {("claude", "main"): source}
    reg._by_conversation["conv_new"] = {("claude", "main"): target}

    with pytest.raises(RuntimeError, match="already exists"):
        reg.transfer("conv_old", "conv_new", "claude", "main")

    assert reg.get("conv_old", "claude", "main") is source
    assert reg.get("conv_new", "claude", "main") is target


# ── Real-tmux lifecycle tests ─────────────────────────────────

pytestmark_tmux = pytest.mark.skipif(
    shutil.which("tmux") is None,
    reason="tmux not installed; registry lifecycle tests need a real tmux on PATH",
)


@pytest.fixture
def bash_spec(tmp_path: Path) -> TerminalEnvSpec:
    """A minimal :class:`TerminalEnvSpec` with sandbox=none anchored at tmp_path.

    :param tmp_path: Pytest's tmpdir — the working directory for the
        spawned tmux. Sandbox is forced off so the test doesn't depend
        on bwrap / macOS sandbox availability.
    :returns: A :class:`TerminalEnvSpec` ready to launch.
    """
    return TerminalEnvSpec(
        command="bash",
        os_env=OSEnvSpec(
            type="caller_process",
            cwd=str(tmp_path),
            sandbox=OSEnvSandboxSpec(type="none"),
        ),
    )


@pytest.fixture
async def cleanup(reg_with_tmux: TerminalRegistry) -> AsyncIterator[None]:
    """
    Tear down every terminal at test exit. Must come AFTER the
    registry fixture so its teardown runs before pytest discards
    the registry.

    :param reg_with_tmux: The registry fixture.
    :yields: ``None`` — value isn't consumed.
    """
    yield
    await reg_with_tmux.shutdown()


@pytest.fixture
def reg_with_tmux() -> TerminalRegistry:
    """Fresh registry for each tmux-backed test."""
    return TerminalRegistry()


@pytestmark_tmux
async def test_launch_get_close_round_trip(
    reg_with_tmux: TerminalRegistry,
    bash_spec: TerminalEnvSpec,
    cleanup: None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    ``launch`` registers the instance, ``get`` finds it, ``close``
    removes it. The most basic happy path through the registry.
    """
    del cleanup  # consumed for teardown side-effect
    caplog.set_level(logging.INFO, logger=registry_mod.__name__)
    instance = await reg_with_tmux.launch("conv_a", "bash", "s1", bash_spec)
    assert instance.running, (
        "Instance should be running after launch; if not, tmux spawn failed silently."
    )
    # The launch reports where its time went, including the tmux subprocess itself.
    (launched,) = [
        r for r in caplog.records if getattr(r, "event_name", None) == "terminal_launched"
    ]
    timings = launched.attributes  # type: ignore[attr-defined]
    assert launched.session_id == "conv_a"  # type: ignore[attr-defined]
    assert 0 <= timings["tmux_exec_ms"] <= timings["spawn_ms"] <= timings["total_ms"]
    assert {"model_access_ms", "environment_ms", "create_ms", "liveness_ms"} <= timings.keys()
    # Same instance is returned on get.
    assert reg_with_tmux.get("conv_a", "bash", "s1") is instance

    closed = await reg_with_tmux.close("conv_a", "bash", "s1")
    assert closed is True, (
        "Close should return True for a live instance. False "
        "would mean the registry forgot the entry between "
        "launch and close."
    )
    # And the entry is gone.
    assert reg_with_tmux.get("conv_a", "bash", "s1") is None


@pytestmark_tmux
async def test_launch_idempotent_returns_existing_instance(
    reg_with_tmux: TerminalRegistry,
    bash_spec: TerminalEnvSpec,
    cleanup: None,
) -> None:
    """
    Launching the same triple twice returns the SAME instance
    (no second tmux spawned). Required so the LLM's retries on
    transient errors don't leak orphan tmux sessions.
    """
    del cleanup
    first = await reg_with_tmux.launch("conv_a", "bash", "s1", bash_spec)
    second = await reg_with_tmux.launch("conv_a", "bash", "s1", bash_spec)
    assert first is second, (
        "Idempotent launch must return the existing instance. If "
        "first is not second, the registry is spawning a fresh "
        "tmux on every launch — a leak."
    )


@pytestmark_tmux
@pytest.mark.timeout(20)
async def test_stale_liveness_cleanup_preserves_real_replacement(
    reg_with_tmux: TerminalRegistry,
    bash_spec: TerminalEnvSpec,
    cleanup: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A delayed probe of a dead terminal cannot kill its live replacement."""
    del cleanup
    stale = await reg_with_tmux.launch("conv_a", "bash", "s1", bash_spec)
    await stale._tmux("kill-session", "-t", stale.tmux_target)
    probed = asyncio.Event()
    release_probe = asyncio.Event()
    original_is_alive = stale.is_alive

    async def delayed_is_alive() -> bool:
        alive = await original_is_alive()
        assert not alive
        probed.set()
        await release_probe.wait()
        return alive

    monkeypatch.setattr(stale, "is_alive", delayed_is_alive)
    pending = asyncio.create_task(reg_with_tmux.launch("conv_a", "bash", "s1", bash_spec))
    try:
        await asyncio.wait_for(probed.wait(), timeout=5)
        replacement = await reg_with_tmux.launch("conv_a", "bash", "s1", bash_spec)
        assert not stale.private_dir.exists()
        assert await replacement.is_alive()
        replacement_lock = reg_with_tmux.get_instance_lock("conv_a", "bash", "s1")
        release_probe.set()
        result = await asyncio.wait_for(pending, timeout=5)

        assert await replacement.is_alive(), "stale liveness cleanup killed the replacement"
        assert replacement.socket_path.exists()
        assert result is replacement
        assert reg_with_tmux.get("conv_a", "bash", "s1") is replacement
        assert reg_with_tmux.get_instance_lock("conv_a", "bash", "s1") is replacement_lock
        assert replacement.lifecycle_trace.cleanup_started_at is None
    finally:
        release_probe.set()
        await asyncio.gather(pending, return_exceptions=True)


@pytestmark_tmux
async def test_distinct_session_keys_get_distinct_instances(
    reg_with_tmux: TerminalRegistry,
    bash_spec: TerminalEnvSpec,
    cleanup: None,
) -> None:
    """
    Two different session_keys for the same terminal name produce
    two independent :class:`TerminalInstance` objects with distinct
    sockets. Validates the (name, session_key) keying.
    """
    del cleanup
    s1 = await reg_with_tmux.launch("conv_a", "bash", "s1", bash_spec)
    s2 = await reg_with_tmux.launch("conv_a", "bash", "s2", bash_spec)
    assert s1 is not s2
    assert s1.socket_path != s2.socket_path, (
        "Distinct session keys must spawn distinct tmux sockets. "
        "If they match, the registry collapsed (name, key) to "
        "name-only."
    )


@pytestmark_tmux
async def test_distinct_conversations_isolated(
    reg_with_tmux: TerminalRegistry,
    bash_spec: TerminalEnvSpec,
    cleanup: None,
) -> None:
    """
    Two conversations launching ``bash:s1`` get two distinct
    instances. Conversations must not share terminal state.
    """
    del cleanup
    inst_a = await reg_with_tmux.launch("conv_a", "bash", "s1", bash_spec)
    inst_b = await reg_with_tmux.launch("conv_b", "bash", "s1", bash_spec)
    assert inst_a is not inst_b
    # Cross-conversation get returns None — no leakage.
    assert reg_with_tmux.get("conv_a", "bash", "s1") is inst_a
    assert reg_with_tmux.get("conv_b", "bash", "s1") is inst_b


@pytestmark_tmux
async def test_list_for_conversation_returns_only_owners_terminals(
    reg_with_tmux: TerminalRegistry,
    bash_spec: TerminalEnvSpec,
    cleanup: None,
) -> None:
    """
    ``list_for_conversation`` returns only the requested
    conversation's terminals — no leakage of other conversations'
    sessions.
    """
    del cleanup
    await reg_with_tmux.launch("conv_a", "bash", "s1", bash_spec)
    await reg_with_tmux.launch("conv_a", "bash", "s2", bash_spec)
    await reg_with_tmux.launch("conv_b", "bash", "s1", bash_spec)

    listed_a = reg_with_tmux.list_for_conversation("conv_a")
    listed_b = reg_with_tmux.list_for_conversation("conv_b")
    a_keys = {(e.terminal_name, e.session_key) for e in listed_a}
    b_keys = {(e.terminal_name, e.session_key) for e in listed_b}
    assert a_keys == {("bash", "s1"), ("bash", "s2")}
    assert b_keys == {("bash", "s1")}


@pytestmark_tmux
async def test_cleanup_conversation_closes_all_owners_terminals(
    reg_with_tmux: TerminalRegistry,
    bash_spec: TerminalEnvSpec,
) -> None:
    """
    ``cleanup_conversation`` closes every terminal owned by the
    conversation and drops the per-conversation slot. Other
    conversations' terminals are untouched.

    What breaks if this fails: workflow exit doesn't release tmux
    sessions; orphans accumulate across the Omnigent process lifetime.
    """
    await reg_with_tmux.launch("conv_a", "bash", "s1", bash_spec)
    await reg_with_tmux.launch("conv_a", "bash", "s2", bash_spec)
    inst_b = await reg_with_tmux.launch("conv_b", "bash", "s1", bash_spec)

    await reg_with_tmux.cleanup_conversation("conv_a")

    # conv_a slot is gone — both entries cleared.
    assert reg_with_tmux.list_for_conversation("conv_a") == []
    assert reg_with_tmux.get("conv_a", "bash", "s1") is None
    assert reg_with_tmux.get("conv_a", "bash", "s2") is None

    # conv_b is untouched — isolation invariant.
    assert reg_with_tmux.get("conv_b", "bash", "s1") is inst_b

    # Cleanup the surviving instance.
    await reg_with_tmux.cleanup_conversation("conv_b")


@pytestmark_tmux
async def test_close_after_cleanup_returns_false(
    reg_with_tmux: TerminalRegistry,
    bash_spec: TerminalEnvSpec,
) -> None:
    """
    Closing a terminal that ``cleanup_conversation`` already
    removed returns ``False`` — no double-close errors.
    """
    await reg_with_tmux.launch("conv_a", "bash", "s1", bash_spec)
    await reg_with_tmux.cleanup_conversation("conv_a")
    # Subsequent close on the now-cleared entry: idempotent False.
    assert await reg_with_tmux.close("conv_a", "bash", "s1") is False


@pytestmark_tmux
async def test_shutdown_clears_all_conversations(
    reg_with_tmux: TerminalRegistry,
    bash_spec: TerminalEnvSpec,
) -> None:
    """
    ``shutdown`` closes every terminal in every conversation and
    leaves the registry empty. Drives the FastAPI lifespan
    shutdown path.
    """
    await reg_with_tmux.launch("conv_a", "bash", "s1", bash_spec)
    await reg_with_tmux.launch("conv_b", "bash", "s1", bash_spec)
    assert sorted(reg_with_tmux.active_conversation_ids()) == ["conv_a", "conv_b"]

    await reg_with_tmux.shutdown()
    assert reg_with_tmux.active_conversation_ids() == []
    # Confirm the per-conversation slot is also gone (not just
    # emptied with a stale key).
    assert reg_with_tmux.list_for_conversation("conv_a") == []
    assert reg_with_tmux.list_for_conversation("conv_b") == []


# ── Additional pure-bookkeeping tests (no tmux) ─────────────


def test_get_instance_lock_returns_none_for_unknown_triple() -> None:
    """
    ``get_instance_lock`` returns ``None`` for a triple that was never
    registered. Callers treat ``None`` as "not running" and surface
    an error to the LLM.
    """
    reg = TerminalRegistry()
    assert reg.get_instance_lock("conv_nope", "bash", "s1") is None


def test_get_instance_lock_returns_lock_after_manual_registration(tmp_path: Path) -> None:
    """
    After manually inserting an instance and its lock (as ``launch``
    would), ``get_instance_lock`` returns the same lock object.
    """
    reg = TerminalRegistry()
    lock = threading.Lock()
    instance = TerminalInstance(
        name="bash",
        session_key="s1",
        socket_path=tmp_path / "bash.sock",
        private_dir=tmp_path / "bash",
        running=True,
    )
    reg._by_conversation["conv_a"] = {("bash", "s1"): instance}
    reg._instance_locks[("conv_a", "bash", "s1")] = lock

    assert reg.get_instance_lock("conv_a", "bash", "s1") is lock


def test_transfer_nonexistent_source_returns_false() -> None:
    """
    Transferring from a conversation that has no terminals returns
    ``False`` without raising. This is the expected path when the
    source conversation was already cleaned up.
    """
    reg = TerminalRegistry()
    assert reg.transfer("no_such_conv", "target_conv", "bash", "s1") is False


def test_transfer_nonexistent_terminal_in_source_returns_false(tmp_path: Path) -> None:
    """
    Transferring a specific terminal that doesn't exist in the source
    conversation returns ``False``. The source conversation itself
    exists but the named terminal does not.
    """
    reg = TerminalRegistry()
    instance = TerminalInstance(
        name="other",
        session_key="s1",
        socket_path=tmp_path / "other.sock",
        private_dir=tmp_path / "other",
        running=True,
    )
    reg._by_conversation["conv_a"] = {("other", "s1"): instance}

    assert reg.transfer("conv_a", "conv_b", "bash", "s1") is False


def test_transfer_cleans_up_empty_source_slot(tmp_path: Path) -> None:
    """
    After transferring the last terminal from a conversation, the
    source conversation's slot is removed from ``_by_conversation``
    entirely — not left as an empty dict.
    """
    reg = TerminalRegistry()
    instance = TerminalInstance(
        name="bash",
        session_key="s1",
        socket_path=tmp_path / "bash.sock",
        private_dir=tmp_path / "bash",
        running=True,
    )
    lock = threading.Lock()
    reg._by_conversation["conv_old"] = {("bash", "s1"): instance}
    reg._instance_locks[("conv_old", "bash", "s1")] = lock

    reg.transfer("conv_old", "conv_new", "bash", "s1")

    assert "conv_old" not in reg._by_conversation
    assert reg.active_conversation_ids() == ["conv_new"]


def test_conversation_link_for_id_treats_whitespace_only_as_no_base() -> None:
    """
    A base_url of whitespace-only is treated the same as ``None`` —
    falls back to a relative path. This guards against config entries
    that are accidentally blank.
    """
    assert conversation_link_for_id("conv_x", base_url="   ") == "/c/conv_x"


def test_list_for_conversation_returns_terminal_list_entries(tmp_path: Path) -> None:
    """
    ``list_for_conversation`` returns :class:`TerminalListEntry`
    dataclass instances with the correct fields populated.
    """
    reg = TerminalRegistry()
    inst = TerminalInstance(
        name="bash",
        session_key="s1",
        socket_path=tmp_path / "bash.sock",
        private_dir=tmp_path / "bash",
        running=True,
    )
    reg._by_conversation["conv_a"] = {("bash", "s1"): inst}

    entries = reg.list_for_conversation("conv_a")
    assert len(entries) == 1
    entry = entries[0]
    assert isinstance(entry, TerminalListEntry)
    assert entry.terminal_name == "bash"
    assert entry.session_key == "s1"
    assert entry.instance is inst


def test_list_for_conversation_snapshot_isolation(tmp_path: Path) -> None:
    """
    The list returned by ``list_for_conversation`` is a snapshot:
    mutating the returned list does not affect the registry's internal
    state.
    """
    reg = TerminalRegistry()
    inst = TerminalInstance(
        name="bash",
        session_key="s1",
        socket_path=tmp_path / "bash.sock",
        private_dir=tmp_path / "bash",
        running=True,
    )
    reg._by_conversation["conv_a"] = {("bash", "s1"): inst}

    entries = reg.list_for_conversation("conv_a")
    entries.clear()  # mutate the returned list

    # Internal state should be unchanged.
    assert len(reg.list_for_conversation("conv_a")) == 1


def test_conversation_link_for_id_method_delegates_to_module_function() -> None:
    """
    The instance method ``TerminalRegistry.conversation_link_for_id``
    delegates to the module-level function with the registry's
    configured base URL.
    """
    reg = TerminalRegistry(conversation_link_base_url=None)
    assert reg.conversation_link_for_id("conv_abc") == "/c/conv_abc"

    reg2 = TerminalRegistry(conversation_link_base_url="http://localhost:6767")
    link = reg2.conversation_link_for_id("conv_abc")
    assert link.startswith("http://localhost:6767")
    assert "conv_abc" in link


async def test_close_removes_instance_lock(tmp_path: Path) -> None:
    """
    After ``close``, the per-instance lock is removed so
    ``get_instance_lock`` returns ``None``. Subsequent tool calls
    that try to acquire the lock see "not running" rather than
    operating on a closed tmux session.
    """
    reg = TerminalRegistry()
    instance = TerminalInstance(
        name="bash",
        session_key="s1",
        socket_path=tmp_path / "bash.sock",
        private_dir=tmp_path / "bash",
        running=True,
    )
    instance.close = AsyncMock()  # type: ignore[method-assign]
    lock = threading.Lock()
    reg._by_conversation["conv_a"] = {("bash", "s1"): instance}
    reg._instance_locks[("conv_a", "bash", "s1")] = lock

    result = await reg.close("conv_a", "bash", "s1")

    assert result is True
    assert reg.get_instance_lock("conv_a", "bash", "s1") is None
    instance.close.assert_awaited_once()


async def test_close_with_timeout_still_returns_true(tmp_path: Path) -> None:
    """
    If ``instance.close()`` times out, ``close`` still returns ``True``
    (the instance was found and removal from the registry succeeded).
    The timeout is logged but does not propagate.
    """
    reg = TerminalRegistry()
    instance = TerminalInstance(
        name="bash",
        session_key="s1",
        socket_path=tmp_path / "bash.sock",
        private_dir=tmp_path / "bash",
        running=True,
    )

    async def _hang_forever() -> None:
        await asyncio.sleep(999)

    instance.close = _hang_forever  # type: ignore[method-assign]
    reg._by_conversation["conv_a"] = {("bash", "s1"): instance}
    reg._instance_locks[("conv_a", "bash", "s1")] = threading.Lock()

    # The close should not hang — it uses asyncio.wait_for with _CLOSE_TIMEOUT_S.
    # We patch _CLOSE_TIMEOUT_S to a tiny value so the test finishes quickly.
    import omnigent.terminals.registry as reg_mod

    original = reg_mod._CLOSE_TIMEOUT_S
    reg_mod._CLOSE_TIMEOUT_S = 0.01
    try:
        result = await reg.close("conv_a", "bash", "s1")
    finally:
        reg_mod._CLOSE_TIMEOUT_S = original

    assert result is True
    assert reg.get("conv_a", "bash", "s1") is None


async def test_cleanup_conversation_tolerates_close_exception(tmp_path: Path) -> None:
    """
    ``cleanup_conversation`` swallows exceptions from individual
    ``instance.close()`` calls and continues closing the remaining
    terminals. This ensures a wedged terminal cannot block cleanup
    of its siblings.
    """
    reg = TerminalRegistry()
    good_instance = TerminalInstance(
        name="bash",
        session_key="s1",
        socket_path=tmp_path / "good.sock",
        private_dir=tmp_path / "good",
        running=True,
    )
    good_instance.close = AsyncMock()  # type: ignore[method-assign]
    bad_instance = TerminalInstance(
        name="bash",
        session_key="s2",
        socket_path=tmp_path / "bad.sock",
        private_dir=tmp_path / "bad",
        running=True,
    )

    async def _explode() -> None:
        raise RuntimeError("tmux gone")

    bad_instance.close = _explode  # type: ignore[method-assign]

    reg._by_conversation["conv_a"] = {
        ("bash", "s1"): good_instance,
        ("bash", "s2"): bad_instance,
    }
    reg._instance_locks[("conv_a", "bash", "s1")] = threading.Lock()
    reg._instance_locks[("conv_a", "bash", "s2")] = threading.Lock()

    # Should not raise despite bad_instance.close() exploding.
    await reg.cleanup_conversation("conv_a")

    assert reg.active_conversation_ids() == []
    # The good instance's close was still called.
    good_instance.close.assert_awaited_once()


async def test_shutdown_tolerates_close_exception(tmp_path: Path) -> None:
    """
    ``shutdown`` swallows exceptions from individual ``instance.close()``
    calls, just like ``cleanup_conversation``. A stuck instance in one
    conversation must not prevent cleanup of instances in other
    conversations.
    """
    reg = TerminalRegistry()
    good = TerminalInstance(
        name="bash",
        session_key="s1",
        socket_path=tmp_path / "good.sock",
        private_dir=tmp_path / "good",
        running=True,
    )
    good.close = AsyncMock()  # type: ignore[method-assign]
    bad = TerminalInstance(
        name="bash",
        session_key="s1",
        socket_path=tmp_path / "bad.sock",
        private_dir=tmp_path / "bad",
        running=True,
    )

    async def _explode() -> None:
        raise RuntimeError("tmux gone")

    bad.close = _explode  # type: ignore[method-assign]

    reg._by_conversation["conv_a"] = {("bash", "s1"): bad}
    reg._by_conversation["conv_b"] = {("bash", "s1"): good}
    reg._instance_locks[("conv_a", "bash", "s1")] = threading.Lock()
    reg._instance_locks[("conv_b", "bash", "s1")] = threading.Lock()

    await reg.shutdown()

    assert reg.active_conversation_ids() == []
    good.close.assert_awaited_once()


def test_multiple_terminals_per_conversation(tmp_path: Path) -> None:
    """
    A single conversation can hold multiple terminals with different
    names and session keys. ``list_for_conversation`` returns all of
    them and ``get`` retrieves each individually.
    """
    reg = TerminalRegistry()
    instances = {}
    for name, key in [("bash", "s1"), ("bash", "s2"), ("python", "s1")]:
        inst = TerminalInstance(
            name=name,
            session_key=key,
            socket_path=tmp_path / f"{name}_{key}.sock",
            private_dir=tmp_path / f"{name}_{key}",
            running=True,
        )
        instances[(name, key)] = inst

    reg._by_conversation["conv_a"] = dict(instances)

    entries = reg.list_for_conversation("conv_a")
    assert len(entries) == 3
    entry_keys = {(e.terminal_name, e.session_key) for e in entries}
    assert entry_keys == {("bash", "s1"), ("bash", "s2"), ("python", "s1")}

    for (name, key), inst in instances.items():
        assert reg.get("conv_a", name, key) is inst


def test_publish_if_registered_runs_only_for_the_registered_instance(tmp_path: Path) -> None:
    """Publication is skipped once the key belongs to another instance or to none."""
    reg = TerminalRegistry()
    mine = TerminalInstance(
        name="claude",
        session_key="main",
        socket_path=tmp_path / "mine" / "tmux.sock",
        private_dir=tmp_path / "mine",
    )
    successor = TerminalInstance(
        name="claude",
        session_key="main",
        socket_path=tmp_path / "successor" / "tmux.sock",
        private_dir=tmp_path / "successor",
    )
    reg._by_conversation["conv_publish"] = {("claude", "main"): mine}
    published: list[str] = []

    assert reg.publish_if_registered(
        "conv_publish", "claude", "main", mine, lambda: published.append("mine")
    )
    reg._by_conversation["conv_publish"] = {("claude", "main"): successor}
    assert not reg.publish_if_registered(
        "conv_publish", "claude", "main", mine, lambda: published.append("retired")
    )
    assert not reg.publish_if_registered(
        "conv_missing", "claude", "main", mine, lambda: published.append("missing")
    )
    assert published == ["mine"]


def test_publish_if_registered_holds_the_lock_while_publishing(tmp_path: Path) -> None:
    """A successor registered concurrently waits until the publication has finished."""
    reg = TerminalRegistry()
    mine = TerminalInstance(
        name="claude",
        session_key="main",
        socket_path=tmp_path / "mine" / "tmux.sock",
        private_dir=tmp_path / "mine",
    )
    successor = TerminalInstance(
        name="claude",
        session_key="main",
        socket_path=tmp_path / "successor" / "tmux.sock",
        private_dir=tmp_path / "successor",
    )
    reg._by_conversation["conv_publish"] = {("claude", "main"): mine}
    replacing = threading.Event()
    published = threading.Event()
    replaced_after_publish: list[bool] = []

    def _replace_like_launch() -> None:
        replacing.set()
        with reg._lock:  # launch() registers a successor under this same lock
            reg._by_conversation["conv_publish"] = {("claude", "main"): successor}
        replaced_after_publish.append(published.is_set())

    replacer = threading.Thread(target=_replace_like_launch)

    def _publish() -> None:
        replacer.start()
        assert replacing.wait(5)
        time.sleep(0.1)  # let the replacer block on the lock before publication ends
        published.set()

    assert reg.publish_if_registered("conv_publish", "claude", "main", mine, _publish)
    replacer.join(5)
    assert replaced_after_publish == [True], "the replacement must wait for the publication"
    assert reg.get("conv_publish", "claude", "main") is successor


# ── Durable terminal rehydration, fencing, persistence & safety ──


_needs_tmux = pytest.mark.skipif(
    shutil.which("tmux") is None,
    reason="tmux not installed; durable terminal tests require tmux on PATH",
)


@_needs_tmux
def test_rehydrate_preserves_manifest_and_retries_after_transient_timeout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Transient tmux probe timeouts or read OSErrors must not unlink manifests or poison cache."""
    state_dir = tmp_path / "terminal_state"
    conv_id = "conv_durable_transient"
    spec = TerminalEnvSpec(command="bash")
    reg_before = TerminalRegistry(state_dir=state_dir)
    reg_after = TerminalRegistry(state_dir=state_dir)
    try:
        inst = asyncio.run(reg_before.launch(conv_id, "bash", "s1", spec, agent_accessible=True))
        manifest_path = reg_before._manifest_path(conv_id, "bash", "s1")
        assert inst.durable_persisted is True
        assert manifest_path.is_file()
        asyncio.run(reg_before.shutdown(preserve_durable=True))

        # First probe simulates a transient timeout ("indeterminate").
        real_probe = registry_mod.probe_tmux_server_live_session
        calls = 0

        def _flaky_probe(socket_path: Path) -> str:
            nonlocal calls
            calls += 1
            if calls == 1:
                return "indeterminate"
            return real_probe(socket_path)

        monkeypatch.setattr(registry_mod, "probe_tmux_server_live_session", _flaky_probe)

        assert reg_after.list_for_conversation(conv_id) == []
        assert manifest_path.is_file(), "manifest must be preserved on indeterminate probe"
        assert conv_id not in reg_after._rehydrated_conversations

        # Second call retries and adopts the live shell cleanly.
        entries = reg_after.list_for_conversation(conv_id)
        assert len(entries) == 1
        assert entries[0].terminal_name == "bash"
        assert entries[0].session_key == "s1"
        assert conv_id in reg_after._rehydrated_conversations

        # Transient OSError while reading the manifest also preserves it for retry.
        reg_oserror = TerminalRegistry(state_dir=state_dir)
        real_open = os.open
        open_attempts = 0

        def _flaky_open(path: object, flags: int, *args: object, **kwargs: object) -> int:
            nonlocal open_attempts
            if Path(os.fspath(path)) == manifest_path and open_attempts == 0:  # type: ignore[arg-type]
                open_attempts += 1
                raise PermissionError("transient EACCES")
            return real_open(path, flags, *args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(os, "open", _flaky_open)
        assert reg_oserror.list_for_conversation(conv_id) == []
        assert manifest_path.is_file()
        assert conv_id not in reg_oserror._rehydrated_conversations
        assert len(reg_oserror.list_for_conversation(conv_id)) == 1

        # Transient PermissionError during directory scan leaves conversation retryable.
        reg_scandir_err = TerminalRegistry(state_dir=state_dir)
        conv_dir = reg_scandir_err._conversation_state_dir(conv_id)
        real_scandir = os.scandir
        scandir_attempts = 0

        def _flaky_scandir(path: object = ".") -> object:
            nonlocal scandir_attempts
            if Path(os.fspath(path)) == conv_dir and scandir_attempts == 0:  # type: ignore[arg-type]
                scandir_attempts += 1
                raise PermissionError("transient EACCES on scandir")
            return real_scandir(path)  # type: ignore[arg-type]

        monkeypatch.setattr(os, "scandir", _flaky_scandir)
        assert reg_scandir_err.list_for_conversation(conv_id) == []
        assert manifest_path.is_file()
        assert conv_id not in reg_scandir_err._rehydrated_conversations
        assert len(reg_scandir_err.list_for_conversation(conv_id)) == 1
    finally:
        asyncio.run(reg_after.shutdown())
        asyncio.run(reg_before.shutdown())


@_needs_tmux
def test_concurrent_list_during_cleanup_conversation_leaves_no_stale_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A concurrent list_for_conversation during cleanup_conversation cannot resurrect entries."""
    state_dir = tmp_path / "terminal_state"
    conv_id = "conv_durable_cleanup_race"
    spec = TerminalEnvSpec(command="bash")
    reg_before = TerminalRegistry(state_dir=state_dir)
    reg_after = TerminalRegistry(state_dir=state_dir)
    try:
        inst = asyncio.run(reg_before.launch(conv_id, "bash", "s1", spec, agent_accessible=True))
        socket_path = inst.socket_path
        asyncio.run(reg_before.shutdown(preserve_durable=True))

        real_probe = registry_mod.probe_tmux_server_live_session
        reader_in_probe = threading.Event()
        release_reader = threading.Event()
        reader_thread_id: list[int] = []
        reader_probe_calls = 0

        def _gated_probe(path: Path) -> str:
            nonlocal reader_probe_calls
            if reader_thread_id and threading.get_ident() == reader_thread_id[0]:
                reader_probe_calls += 1
                if reader_probe_calls == 1:
                    result = real_probe(path)
                    reader_in_probe.set()
                    assert release_reader.wait(5)
                    return result
                # Keep returning "alive" so the reader's post-rehydration liveness sweep
                # cannot mask a stale publication by self-reaping it.
                return "alive"
            return real_probe(path)

        monkeypatch.setattr(registry_mod, "probe_tmux_server_live_session", _gated_probe)

        reader_entries: list[TerminalListEntry] = []

        def _reader() -> None:
            reader_thread_id.append(threading.get_ident())
            reader_entries.extend(reg_after.list_for_conversation(conv_id))

        reader = threading.Thread(target=_reader)
        reader.start()
        assert reader_in_probe.wait(5)

        # While the reader is mid-probe (holding an "alive" result), clean up the conversation.
        asyncio.run(reg_after.cleanup_conversation(conv_id))
        release_reader.set()
        reader.join(5)

        # Assert directly BEFORE any subsequent list/get call that might reap dead entries.
        assert reader_probe_calls == 1
        assert reader_entries == []
        assert reg_after._by_conversation == {}
        assert reg_after._instance_locks == {}
        assert list(state_dir.rglob("*.json")) == []
        assert real_probe(socket_path) == "dead"
        assert reg_after.list_for_conversation(conv_id) == []
        assert reg_after.get(conv_id, "bash", "s1") is None
        assert reg_after.get_instance_lock(conv_id, "bash", "s1") is None
    finally:
        asyncio.run(reg_after.shutdown())
        asyncio.run(reg_before.shutdown())


@_needs_tmux
def test_readopted_terminal_cleaned_up_after_shell_exit(
    tmp_path: Path,
) -> None:
    """When a re-adopted shell exits, list/get remove it and clean up manifest + private dir."""
    state_dir = tmp_path / "terminal_state"
    conv_id = "conv_durable_adopted_exit"
    spec = TerminalEnvSpec(command="bash")
    reg_before = TerminalRegistry(state_dir=state_dir)
    reg_after = TerminalRegistry(state_dir=state_dir)
    try:
        inst = asyncio.run(reg_before.launch(conv_id, "bash", "s1", spec, agent_accessible=True))
        private_dir = inst.private_dir
        manifest_path = reg_before._manifest_path(conv_id, "bash", "s1")
        asyncio.run(reg_before.shutdown(preserve_durable=True))

        entries = reg_after.list_for_conversation(conv_id)
        assert len(entries) == 1
        adopted = entries[0].instance
        assert adopted.adopted is True

        asyncio.run(adopted.send(text="exit", keys="Enter"))

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if reg_after.list_for_conversation(conv_id) == []:
                break
            time.sleep(0.1)

        assert reg_after.list_for_conversation(conv_id) == []
        assert reg_after.get(conv_id, "bash", "s1") is None
        assert reg_after.get_instance_lock(conv_id, "bash", "s1") is None
        assert not manifest_path.exists()
        assert not private_dir.exists()
    finally:
        asyncio.run(reg_after.shutdown())
        asyncio.run(reg_before.shutdown())


@_needs_tmux
def test_failed_manifest_write_on_launch_closes_server_on_shutdown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If durable manifest write fails on launch, shutdown(preserve_durable=True) closes it."""
    state_dir = tmp_path / "terminal_state"
    conv_id = "conv_durable_launch_fail"
    spec = TerminalEnvSpec(command="bash")
    reg = TerminalRegistry(state_dir=state_dir)

    real_write = TerminalRegistry._write_json_atomic

    def _fail_manifest_write(path: Path, payload: dict[str, object]) -> None:
        if state_dir in path.parents:
            raise OSError("simulated disk full")
        real_write(path, payload)

    monkeypatch.setattr(TerminalRegistry, "_write_json_atomic", staticmethod(_fail_manifest_write))

    try:
        inst = asyncio.run(reg.launch(conv_id, "bash", "s1", spec, agent_accessible=True))
        socket_path = inst.socket_path
        marker_path = inst.private_dir / registry_mod.DURABLE_TERMINAL_MARKER
        assert inst.durable_persisted is False
        assert not marker_path.exists(), "marker must not be stranded when manifest write fails"

        asyncio.run(reg.shutdown(preserve_durable=True))
        assert registry_mod.probe_tmux_server_live_session(socket_path) == "dead"
    finally:
        asyncio.run(reg.shutdown())


@_needs_tmux
def test_failed_manifest_write_on_transfer_preserves_source(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Failed destination manifest write on transfer keeps source state and manifest intact."""
    state_dir = tmp_path / "terminal_state"
    src_conv = "conv_durable_transfer_src"
    dst_conv = "conv_durable_transfer_dst"
    spec = TerminalEnvSpec(command="bash")
    reg = TerminalRegistry(state_dir=state_dir)
    try:
        inst = asyncio.run(reg.launch(src_conv, "bash", "s1", spec, agent_accessible=True))
        src_manifest = reg._manifest_path(src_conv, "bash", "s1")
        dst_manifest = reg._manifest_path(dst_conv, "bash", "s1")
        marker_path = inst.private_dir / registry_mod.DURABLE_TERMINAL_MARKER
        assert src_manifest.is_file()

        real_write = TerminalRegistry._write_json_atomic

        def _fail_dst_write(path: Path, payload: dict[str, object]) -> None:
            if path == dst_manifest:
                raise OSError("simulated destination write failure")
            real_write(path, payload)

        monkeypatch.setattr(TerminalRegistry, "_write_json_atomic", staticmethod(_fail_dst_write))

        assert reg.transfer(src_conv, dst_conv, "bash", "s1") is False
        assert reg.get(src_conv, "bash", "s1") is inst
        assert reg.get(dst_conv, "bash", "s1") is None
        assert src_manifest.is_file()
        assert not dst_manifest.exists()
        assert json.loads(marker_path.read_text(encoding="utf-8"))["conversation_id"] == src_conv
    finally:
        asyncio.run(reg.shutdown())


def test_rehydrate_rejects_unsafe_or_mismatched_manifests(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Manifests with out-of-root, symlinked, or mismatched paths/markers are rejected safely."""
    state_dir = tmp_path / "terminal_state"
    fake_tmp_root = tmp_path / "term_root"
    fake_tmp_root.mkdir()
    monkeypatch.setattr(registry_mod, "_terminals_tmp_root", lambda: fake_tmp_root)

    conv_id = "conv_durable_unsafe_manifest"
    reg = TerminalRegistry(state_dir=state_dir)
    conv_dir = reg._conversation_state_dir(conv_id)
    conv_dir.mkdir(parents=True)

    # 1. Out-of-root private_dir with a sentinel file that must never be touched.
    unrelated_dir = tmp_path / "unrelated_user_dir"
    unrelated_dir.mkdir()
    sentinel = unrelated_dir / "keep.txt"
    sentinel.write_text("do not touch", encoding="utf-8")
    out_of_root_manifest = conv_dir / "01_out_of_root.json"
    out_of_root_manifest.write_text(
        json.dumps(
            {
                "version": 1,
                "conversation_id": conv_id,
                "terminal_name": "bash",
                "session_key": "s_out",
                "socket_path": str(unrelated_dir / "tmux.sock"),
                "private_dir": str(unrelated_dir),
            }
        ),
        encoding="utf-8",
    )

    # 2. Symlinked private_dir inside the terminal temp root.
    symlink_target = tmp_path / "symlink_target"
    symlink_target.mkdir()
    symlink_private = fake_tmp_root / f"{registry_mod._TERMINAL_DIR_PREFIX}symlink"
    symlink_private.symlink_to(symlink_target)
    symlink_manifest = conv_dir / "02_symlink_dir.json"
    symlink_manifest.write_text(
        json.dumps(
            {
                "version": 1,
                "conversation_id": conv_id,
                "terminal_name": "bash",
                "session_key": "s_sym",
                "socket_path": str(symlink_private / "tmux.sock"),
                "private_dir": str(symlink_private),
            }
        ),
        encoding="utf-8",
    )

    # 3. Symlinked durable_terminal.json marker.
    sym_marker_dir = fake_tmp_root / f"{registry_mod._TERMINAL_DIR_PREFIX}symmarker"
    sym_marker_dir.mkdir()
    real_marker = tmp_path / "external_marker.json"
    marker_payload = {
        "version": 1,
        "conversation_id": conv_id,
        "terminal_name": "bash",
        "session_key": "s_symmarker",
        "socket_path": str(sym_marker_dir / "tmux.sock"),
        "private_dir": str(sym_marker_dir),
    }
    real_marker.write_text(json.dumps(marker_payload), encoding="utf-8")
    (sym_marker_dir / registry_mod.DURABLE_TERMINAL_MARKER).symlink_to(real_marker)
    sym_marker_manifest = conv_dir / "03_sym_marker.json"
    sym_marker_manifest.write_text(json.dumps(marker_payload), encoding="utf-8")

    # 4. Mismatched durable_terminal.json marker (wrong conversation_id).
    mismatch_dir = fake_tmp_root / f"{registry_mod._TERMINAL_DIR_PREFIX}mismatch"
    mismatch_dir.mkdir()
    (mismatch_dir / registry_mod.DURABLE_TERMINAL_MARKER).write_text(
        json.dumps(
            {
                "version": 1,
                "conversation_id": "other_conv",
                "terminal_name": "bash",
                "session_key": "s_mismatch",
                "socket_path": str(mismatch_dir / "tmux.sock"),
                "private_dir": str(mismatch_dir),
            }
        ),
        encoding="utf-8",
    )
    mismatch_manifest = conv_dir / "04_mismatch.json"
    mismatch_manifest.write_text(
        json.dumps(
            {
                "version": 1,
                "conversation_id": conv_id,
                "terminal_name": "bash",
                "session_key": "s_mismatch",
                "socket_path": str(mismatch_dir / "tmux.sock"),
                "private_dir": str(mismatch_dir),
            }
        ),
        encoding="utf-8",
    )

    # 5. Symlinked manifest file inside conv_dir pointing at an otherwise completely valid
    #    manifest + private_dir + marker pair.
    valid_sym_dir = fake_tmp_root / f"{registry_mod._TERMINAL_DIR_PREFIX}symvalid"
    valid_sym_dir.mkdir()
    valid_sym_payload = {
        "version": 1,
        "conversation_id": conv_id,
        "terminal_name": "bash",
        "session_key": "s_sym_manifest",
        "socket_path": str(valid_sym_dir / "tmux.sock"),
        "private_dir": str(valid_sym_dir),
    }
    (valid_sym_dir / registry_mod.DURABLE_TERMINAL_MARKER).write_text(
        json.dumps(valid_sym_payload),
        encoding="utf-8",
    )
    external_manifest_target = tmp_path / "external_manifest.json"
    external_manifest_target.write_text(json.dumps(valid_sym_payload), encoding="utf-8")
    symlink_manifest_file = conv_dir / "05_symlink_manifest.json"
    symlink_manifest_file.symlink_to(external_manifest_target)

    probe_calls: list[Path] = []
    owner_claim_calls: list[Path] = []

    def _spy_probe(path: Path) -> str:
        probe_calls.append(path)
        return "alive"

    def _spy_owner_claim(path: Path) -> Path:
        owner_claim_calls.append(path)
        return path / "owner.pid"

    monkeypatch.setattr(registry_mod, "probe_tmux_server_live_session", _spy_probe)
    monkeypatch.setattr(registry_mod.owner_claim, "write_owner_claim", _spy_owner_claim)

    assert reg.list_for_conversation(conv_id) == []
    assert probe_calls == [], "invalid manifests must be rejected before probing tmux"
    assert owner_claim_calls == [], "invalid manifests must never write owner.pid"

    # Invalid manifests (and symlink entry) are unlinked; untrusted targets are untouched.
    for mf in (
        out_of_root_manifest,
        symlink_manifest,
        sym_marker_manifest,
        mismatch_manifest,
        symlink_manifest_file,
    ):
        assert not mf.exists() and not mf.is_symlink()
    assert external_manifest_target.is_file()
    assert sentinel.read_text(encoding="utf-8") == "do not touch"
    assert not (unrelated_dir / "owner.pid").exists()
    assert not (symlink_target / "owner.pid").exists()
    assert not (sym_marker_dir / "owner.pid").exists()
    assert not (mismatch_dir / "owner.pid").exists()
    assert not (valid_sym_dir / "owner.pid").exists()


@_needs_tmux
def test_reader_starting_after_close_pop_does_not_republish_closing_key(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reader starting after close() pops the slot cannot republish the closing key/lock."""
    state_dir = tmp_path / "terminal_state"
    conv_id = "conv_durable_close_fence"
    spec = TerminalEnvSpec(command="bash")
    reg_before = TerminalRegistry(state_dir=state_dir)
    reg_after = TerminalRegistry(state_dir=state_dir)
    try:
        inst1 = asyncio.run(reg_before.launch(conv_id, "bash", "s1", spec, agent_accessible=True))
        inst2 = asyncio.run(reg_before.launch(conv_id, "bash", "s2", spec, agent_accessible=True))
        sock1 = inst1.socket_path
        sock2 = inst2.socket_path
        asyncio.run(reg_before.shutdown(preserve_durable=True))

        # First rehydration: s2 is indeterminate so rescans remain enabled; s1 is adopted.
        real_probe = registry_mod.probe_tmux_server_live_session

        def _probe_s2_indeterminate(path: Path) -> str:
            if path == sock2:
                return "indeterminate"
            return real_probe(path)

        monkeypatch.setattr(
            registry_mod, "probe_tmux_server_live_session", _probe_s2_indeterminate
        )
        entries = reg_after.list_for_conversation(conv_id)
        assert [(e.terminal_name, e.session_key) for e in entries] == [("bash", "s1")]
        assert conv_id not in reg_after._rehydrated_conversations
        adopted_s1 = entries[0].instance

        # Pause close() after slot pop & generation bump, before manifest removal finishes.
        close_entered = threading.Event()
        release_close = threading.Event()
        real_close = adopted_s1.close

        async def _gated_close() -> None:
            close_entered.set()
            await asyncio.to_thread(release_close.wait, 5)
            await real_close()

        monkeypatch.setattr(adopted_s1, "close", _gated_close)

        def _run_close() -> None:
            asyncio.run(reg_after.close(conv_id, "bash", "s1"))

        closer = threading.Thread(target=_run_close)
        closer.start()
        assert close_entered.wait(5)

        # Start a reader AFTER close() popped s1 and bumped its generation, while
        # s1's manifest and tmux server are still alive on disk.
        assert reg_after.list_for_conversation(conv_id) == []
        assert ("bash", "s1") not in reg_after._by_conversation.get(conv_id, {})
        assert (conv_id, "bash", "s1") not in reg_after._instance_locks

        release_close.set()
        closer.join(5)
        assert real_probe(sock1) == "dead"
        assert ("bash", "s1") not in reg_after._by_conversation.get(conv_id, {})
        assert (conv_id, "bash", "s1") not in reg_after._instance_locks
    finally:
        monkeypatch.undo()
        asyncio.run(reg_after.cleanup_conversation(conv_id))
        asyncio.run(reg_after.shutdown())
        asyncio.run(reg_before.shutdown())


@_needs_tmux
def test_exit_cleanup_does_not_unlink_replacement_manifest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Dead adopted exit cleanup must never unlink a replacement shell's manifest."""
    state_dir = tmp_path / "terminal_state"
    conv_id = "conv_durable_replace_race"
    spec = TerminalEnvSpec(command="bash")
    reg_before = TerminalRegistry(state_dir=state_dir)
    reg_after = TerminalRegistry(state_dir=state_dir)
    reg_restart = TerminalRegistry(state_dir=state_dir)
    try:
        inst_old = asyncio.run(
            reg_before.launch(conv_id, "bash", "s1", spec, agent_accessible=True)
        )
        old_private_dir = inst_old.private_dir
        manifest_path = reg_before._manifest_path(conv_id, "bash", "s1")
        asyncio.run(reg_before.shutdown(preserve_durable=True))

        entries = reg_after.list_for_conversation(conv_id)
        assert len(entries) == 1
        adopted_old = entries[0].instance

        # Kill the old shell so exit cleanup triggers on list_for_conversation.
        asyncio.run(adopted_old.send(text="exit", keys="Enter"))
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if registry_mod.probe_tmux_server_live_session(adopted_old.socket_path) == "dead":
                break
            time.sleep(0.05)

        # Pause old exit cleanup right after slot pop, right before manifest unlink.
        cleanup_before_unlink = threading.Event()
        release_cleanup = threading.Event()
        real_remove = reg_after._remove_durable_manifest

        def _gated_remove(
            cid: str,
            name: str,
            key: str,
            *,
            expected_private_dir: Path | None = None,
        ) -> None:
            if expected_private_dir == old_private_dir:
                cleanup_before_unlink.set()
                assert release_cleanup.wait(5)
            real_remove(cid, name, key, expected_private_dir=expected_private_dir)

        monkeypatch.setattr(reg_after, "_remove_durable_manifest", _gated_remove)

        cleaner = threading.Thread(target=lambda: reg_after.list_for_conversation(conv_id))
        cleaner.start()
        assert cleanup_before_unlink.wait(5)

        # Concurrently launch a replacement shell for the same key and persist its manifest.
        inst_new = asyncio.run(
            reg_after.launch(conv_id, "bash", "s1", spec, agent_accessible=True)
        )
        assert inst_new.private_dir != old_private_dir
        assert manifest_path.is_file()

        # Let old exit cleanup finish; it must NOT unlink inst_new's manifest.
        release_cleanup.set()
        cleaner.join(5)

        assert manifest_path.is_file(), "replacement manifest was unlinked by old exit cleanup"
        on_disk = json.loads(manifest_path.read_text(encoding="utf-8"))
        assert on_disk["private_dir"] == str(inst_new.private_dir)

        # Verify replacement survives restart.
        asyncio.run(reg_after.shutdown(preserve_durable=True))
        rehydrated = reg_restart.list_for_conversation(conv_id)
        assert len(rehydrated) == 1
        assert rehydrated[0].instance.private_dir == inst_new.private_dir
    finally:
        monkeypatch.undo()
        asyncio.run(reg_restart.shutdown())
        asyncio.run(reg_after.shutdown())
        asyncio.run(reg_before.shutdown())


@_needs_tmux
def test_launch_and_transfer_refuse_unresolved_destination_manifest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Launch and transfer refuse to overwrite a destination key with an unresolved manifest."""
    state_dir = tmp_path / "terminal_state"
    dst_conv = "conv_durable_unresolved_dst"
    src_conv = "conv_durable_unresolved_src"
    spec = TerminalEnvSpec(command="bash")
    reg_before = TerminalRegistry(state_dir=state_dir)
    reg_after = TerminalRegistry(state_dir=state_dir)
    try:
        dst_inst = asyncio.run(
            reg_before.launch(dst_conv, "bash", "s1", spec, agent_accessible=True)
        )
        dst_private_dir = dst_inst.private_dir
        dst_manifest = reg_before._manifest_path(dst_conv, "bash", "s1")
        asyncio.run(reg_before.shutdown(preserve_durable=True))

        # Launch a source terminal in reg_after.
        src_inst = asyncio.run(
            reg_after.launch(src_conv, "bash", "s1", spec, agent_accessible=True)
        )
        src_manifest = reg_after._manifest_path(src_conv, "bash", "s1")

        # Simulate transient indeterminate probe on dst_conv's socket.
        real_probe = registry_mod.probe_tmux_server_live_session

        def _indeterminate_dst(path: Path) -> str:
            if path == dst_inst.socket_path:
                return "indeterminate"
            return real_probe(path)

        monkeypatch.setattr(registry_mod, "probe_tmux_server_live_session", _indeterminate_dst)

        # transfer() returns False (retryable) and preserves both source and destination.
        assert reg_after.transfer(src_conv, dst_conv, "bash", "s1") is False
        assert reg_after.get(src_conv, "bash", "s1") is src_inst
        assert src_manifest.is_file()
        assert dst_manifest.is_file()
        assert json.loads(dst_manifest.read_text(encoding="utf-8"))["private_dir"] == str(
            dst_private_dir
        )

        # launch() raises RuntimeError (retryable) and preserves destination manifest.
        with pytest.raises(RuntimeError, match="unresolved durable session"):
            asyncio.run(reg_after.launch(dst_conv, "bash", "s1", spec, agent_accessible=True))
        assert dst_manifest.is_file()
        assert json.loads(dst_manifest.read_text(encoding="utf-8"))["private_dir"] == str(
            dst_private_dir
        )

        # Once the transient probe failure clears, both destination and source are recoverable.
        monkeypatch.setattr(registry_mod, "probe_tmux_server_live_session", real_probe)
        dst_entries = reg_after.list_for_conversation(dst_conv)
        assert len(dst_entries) == 1
        assert dst_entries[0].instance.private_dir == dst_private_dir
        assert reg_after.get(src_conv, "bash", "s1") is src_inst
    finally:
        monkeypatch.undo()
        asyncio.run(reg_after.shutdown())
        asyncio.run(reg_before.shutdown())


@_needs_tmux
def test_cleanup_conversation_retains_unresolved_manifest_for_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """cleanup_conversation retains unresolved manifests so a retry can close their live shells."""
    state_dir = tmp_path / "terminal_state"
    conv_id = "conv_durable_cleanup_retry"
    spec = TerminalEnvSpec(command="bash")
    reg_before = TerminalRegistry(state_dir=state_dir)
    reg_after = TerminalRegistry(state_dir=state_dir)
    try:
        inst = asyncio.run(reg_before.launch(conv_id, "bash", "s1", spec, agent_accessible=True))
        socket_path = inst.socket_path
        manifest_path = reg_before._manifest_path(conv_id, "bash", "s1")
        asyncio.run(reg_before.shutdown(preserve_durable=True))

        real_probe = registry_mod.probe_tmux_server_live_session
        monkeypatch.setattr(
            registry_mod, "probe_tmux_server_live_session", lambda _path: "indeterminate"
        )

        # First cleanup hits indeterminate probe: manifest must be retained!
        asyncio.run(reg_after.cleanup_conversation(conv_id))
        assert manifest_path.is_file(), "unresolved manifest must not be deleted during cleanup"
        assert real_probe(socket_path) == "alive"

        # Retry cleanup once probe recovers: live shell is adopted, closed, and manifest removed.
        monkeypatch.setattr(registry_mod, "probe_tmux_server_live_session", real_probe)
        asyncio.run(reg_after.cleanup_conversation(conv_id))
        assert not manifest_path.exists()
        assert real_probe(socket_path) == "dead"
    finally:
        monkeypatch.undo()
        asyncio.run(reg_after.shutdown())
        asyncio.run(reg_before.shutdown())


@_needs_tmux
def test_scan_invalid_manifest_unlink_does_not_delete_concurrent_replacement(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An invalid-manifest scan must never unlink a concurrent replacement's valid manifest."""
    state_dir = tmp_path / "terminal_state"
    conv_id = "conv_durable_scan_invalid_race"
    spec = TerminalEnvSpec(command="bash")
    reg = TerminalRegistry(state_dir=state_dir)
    reg_restart = TerminalRegistry(state_dir=state_dir)
    try:
        manifest_path = reg._manifest_path(conv_id, "bash", "s1")
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        stale_private = tmp_path / "missing_private_dir"
        manifest_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "conversation_id": conv_id,
                    "terminal_name": "bash",
                    "session_key": "s1",
                    "socket_path": str(stale_private / "tmux.sock"),
                    "private_dir": str(stale_private),
                }
            ),
            encoding="utf-8",
        )

        scanner_before_unlink = threading.Event()
        release_scanner = threading.Event()
        scanner_tid: list[int] = []
        real_remove_invalid = reg._remove_invalid_manifest_file

        def _gated_remove_invalid(
            cid: str,
            manifest_file: Path,
            *,
            expected_private_dir: str | None = None,
        ) -> bool:
            if scanner_tid and threading.get_ident() == scanner_tid[0]:
                scanner_before_unlink.set()
                assert release_scanner.wait(5)
            return real_remove_invalid(
                cid, manifest_file, expected_private_dir=expected_private_dir
            )

        monkeypatch.setattr(reg, "_remove_invalid_manifest_file", _gated_remove_invalid)

        def _scanner() -> None:
            scanner_tid.append(threading.get_ident())
            reg.list_for_conversation(conv_id)

        scanner = threading.Thread(target=_scanner)
        scanner.start()
        assert scanner_before_unlink.wait(5)

        # Concurrently launch a valid replacement terminal at the same key.
        inst_new = asyncio.run(reg.launch(conv_id, "bash", "s1", spec, agent_accessible=True))
        assert manifest_path.is_file()

        release_scanner.set()
        scanner.join(5)

        assert manifest_path.is_file(), "replacement manifest was unlinked by stale invalid scan"
        on_disk = json.loads(manifest_path.read_text(encoding="utf-8"))
        assert on_disk["private_dir"] == str(inst_new.private_dir)

        asyncio.run(reg.shutdown(preserve_durable=True))
        rehydrated = reg_restart.list_for_conversation(conv_id)
        assert len(rehydrated) == 1
        assert rehydrated[0].instance.private_dir == inst_new.private_dir
    finally:
        monkeypatch.undo()
        asyncio.run(reg_restart.shutdown())
        asyncio.run(reg.shutdown())


@_needs_tmux
def test_inconclusive_close_marks_key_unresolved_and_blocks_overwrite(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Inconclusive close retains manifest, marks key unresolved, and blocks overwrite."""
    state_dir = tmp_path / "terminal_state"
    conv_id = "conv_durable_close_inconclusive"
    src_conv = "conv_durable_close_inconclusive_src"
    spec = TerminalEnvSpec(command="bash")
    reg = TerminalRegistry(state_dir=state_dir)
    try:
        inst = asyncio.run(reg.launch(conv_id, "bash", "s1", spec, agent_accessible=True))
        src_inst = asyncio.run(reg.launch(src_conv, "bash", "s1", spec, agent_accessible=True))
        manifest_path = reg._manifest_path(conv_id, "bash", "s1")
        orig_private_dir = inst.private_dir
        orig_socket = inst.socket_path

        async def _timeout_close() -> None:
            raise TimeoutError("simulated close timeout")

        real_probe = registry_mod.probe_tmux_server_live_session

        def _indeterminate_orig(path: Path) -> str:
            if path == orig_socket:
                return "indeterminate"
            return real_probe(path)

        monkeypatch.setattr(inst, "close", _timeout_close)
        monkeypatch.setattr(registry_mod, "probe_tmux_server_live_session", _indeterminate_orig)

        assert asyncio.run(reg.close(conv_id, "bash", "s1")) is True
        assert manifest_path.is_file()
        assert (conv_id, "bash", "s1") in reg._unresolved_keys
        assert conv_id not in reg._rehydrated_conversations

        # Subsequent launch and transfer must refuse overwrite while unresolved.
        with pytest.raises(RuntimeError, match="unresolved durable session"):
            asyncio.run(reg.launch(conv_id, "bash", "s1", spec, agent_accessible=True))
        assert reg.transfer(src_conv, conv_id, "bash", "s1") is False
        assert reg.get(src_conv, "bash", "s1") is src_inst
        assert json.loads(manifest_path.read_text(encoding="utf-8"))["private_dir"] == str(
            orig_private_dir
        )

        # Once probes recover, discovery re-adopts the still-live shell and clears unresolved.
        monkeypatch.setattr(registry_mod, "probe_tmux_server_live_session", real_probe)
        entries = reg.list_for_conversation(conv_id)
        assert len(entries) == 1
        assert entries[0].instance.private_dir == orig_private_dir
        assert (conv_id, "bash", "s1") not in reg._unresolved_keys
    finally:
        monkeypatch.undo()
        asyncio.run(reg.shutdown())


@_needs_tmux
def test_late_indeterminate_scan_and_invalid_retirement_do_not_block_vacant_key(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Late indeterminate scans and retired invalid manifests must not strand _unresolved_keys."""
    state_dir = tmp_path / "terminal_state"
    conv_id = "conv_durable_late_indeterminate"
    conv_id_invalid = "conv_durable_invalid_retire"
    spec = TerminalEnvSpec(command="bash")
    reg_before = TerminalRegistry(state_dir=state_dir)
    reg_after = TerminalRegistry(state_dir=state_dir)
    try:
        inst = asyncio.run(reg_before.launch(conv_id, "bash", "s1", spec, agent_accessible=True))
        inst_inv = asyncio.run(
            reg_before.launch(conv_id_invalid, "bash", "s1", spec, agent_accessible=True)
        )
        inv_private_dir = inst_inv.private_dir
        inv_socket = inst_inv.socket_path
        inv_manifest = reg_before._manifest_path(conv_id_invalid, "bash", "s1")
        asyncio.run(reg_before.shutdown(preserve_durable=True))

        # Part A: Paused first scan returns "indeterminate" after a newer reader adopted s1.
        real_probe = registry_mod.probe_tmux_server_live_session
        reader1_in_probe = threading.Event()
        release_reader1 = threading.Event()
        reader1_tid: list[int] = []

        def _late_indeterminate_probe(path: Path) -> str:
            if reader1_tid and threading.get_ident() == reader1_tid[0]:
                reader1_in_probe.set()
                assert release_reader1.wait(5)
                return "indeterminate"
            return real_probe(path)

        monkeypatch.setattr(
            registry_mod, "probe_tmux_server_live_session", _late_indeterminate_probe
        )

        def _reader1() -> None:
            reader1_tid.append(threading.get_ident())
            reg_after.list_for_conversation(conv_id)

        t1 = threading.Thread(target=_reader1)
        t1.start()
        assert reader1_in_probe.wait(5)

        # Newer reader adopts s1 cleanly and caches completion.
        entries = reg_after.list_for_conversation(conv_id)
        assert len(entries) == 1
        assert entries[0].instance.private_dir == inst.private_dir
        assert conv_id in reg_after._rehydrated_conversations

        # Late reader finishes with "indeterminate" — must NOT poison _unresolved_keys.
        release_reader1.set()
        t1.join(5)
        assert (conv_id, "bash", "s1") not in reg_after._unresolved_keys

        # Closing s1 leaves the key vacant and reusable by launch().
        assert asyncio.run(reg_after.close(conv_id, "bash", "s1")) is True
        assert (conv_id, "bash", "s1") not in reg_after._unresolved_keys
        replacement = asyncio.run(
            reg_after.launch(conv_id, "bash", "s1", spec, agent_accessible=True)
        )
        assert replacement.running is True

        # Part B: Initial scan marks key unresolved; removing private_dir makes manifest invalid.
        monkeypatch.setattr(
            registry_mod,
            "probe_tmux_server_live_session",
            lambda path: "indeterminate" if path == inv_socket else real_probe(path),
        )
        assert reg_after.list_for_conversation(conv_id_invalid) == []
        assert (conv_id_invalid, "bash", "s1") in reg_after._unresolved_keys

        # Kill the old tmux server and remove its private_dir so validation returns invalid.
        asyncio.run(inst_inv.close())
        assert not inv_private_dir.exists()
        assert inv_manifest.is_file()

        monkeypatch.setattr(registry_mod, "probe_tmux_server_live_session", real_probe)
        assert reg_after.list_for_conversation(conv_id_invalid) == []
        assert not inv_manifest.exists()
        assert conv_id_invalid in reg_after._rehydrated_conversations
        assert (conv_id_invalid, "bash", "s1") not in reg_after._unresolved_keys

        fresh = asyncio.run(
            reg_after.launch(conv_id_invalid, "bash", "s1", spec, agent_accessible=True)
        )
        assert fresh.running is True
    finally:
        monkeypatch.undo()
        asyncio.run(reg_after.shutdown())
        asyncio.run(reg_before.shutdown())


@_needs_tmux
@pytest.mark.parametrize("teardown_mode", ["close", "cleanup_conversation"])
def test_concurrent_launch_and_transfer_refused_during_in_flight_teardown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    teardown_mode: str,
) -> None:
    """In-flight close/cleanup reserves durable keys against concurrent launch and transfer."""
    state_dir = tmp_path / "terminal_state"
    conv_id = f"conv_durable_inflight_{teardown_mode}"
    src_conv = f"conv_durable_inflight_src_{teardown_mode}"
    spec = TerminalEnvSpec(command="bash")
    reg = TerminalRegistry(state_dir=state_dir)
    try:
        orig_inst = asyncio.run(reg.launch(conv_id, "bash", "s1", spec, agent_accessible=True))
        src_inst = asyncio.run(reg.launch(src_conv, "bash", "s1", spec, agent_accessible=True))
        orig_private_dir = orig_inst.private_dir
        orig_socket = orig_inst.socket_path
        manifest_path = reg._manifest_path(conv_id, "bash", "s1")

        teardown_in_flight = threading.Event()
        release_teardown = threading.Event()
        real_tmux = orig_inst._tmux

        async def _stalling_kill_server(*args: str) -> None:
            if args == ("kill-server",):
                teardown_in_flight.set()
                await asyncio.to_thread(release_teardown.wait, 5.0)
                raise TimeoutError("simulated kill-server timeout")
            await real_tmux(*args)

        monkeypatch.setattr(orig_inst, "_tmux", _stalling_kill_server)

        def _run_teardown() -> None:
            async def _inner() -> None:
                if teardown_mode == "close":
                    assert await reg.close(conv_id, "bash", "s1") is True
                else:
                    await reg.cleanup_conversation(conv_id)
                if orig_inst._resource_cleanup_task is not None:
                    await orig_inst._resource_cleanup_task

            asyncio.run(_inner())

        closer = threading.Thread(target=_run_teardown)
        closer.start()
        assert teardown_in_flight.wait(5.0)

        # Teardown is in flight: key is reserved even before timeout records unresolved state.
        assert (conv_id, "bash", "s1") in reg._closing_durable_keys
        assert (conv_id, "bash", "s1") not in reg._unresolved_keys

        with pytest.raises(RuntimeError, match="unresolved durable session"):
            asyncio.run(reg.launch(conv_id, "bash", "s1", spec, agent_accessible=True))
        assert reg.transfer(src_conv, conv_id, "bash", "s1") is False
        assert reg.get(src_conv, "bash", "s1") is src_inst
        assert manifest_path.is_file()
        assert json.loads(manifest_path.read_text(encoding="utf-8"))["private_dir"] == str(
            orig_private_dir
        )

        # Release teardown so it times out and hands off to unresolved fencing.
        release_teardown.set()
        closer.join(5.0)
        assert not closer.is_alive()

        assert (conv_id, "bash", "s1") not in reg._closing_durable_keys
        assert (conv_id, "bash", "s1") in reg._unresolved_keys
        assert orig_private_dir.is_dir()
        assert orig_socket.exists()
        assert manifest_path.is_file()
        assert registry_mod.probe_tmux_server_live_session(orig_socket) == "alive"

        # Original live terminal remains recoverable via discovery.
        entries = reg.list_for_conversation(conv_id)
        assert len(entries) == 1
        assert entries[0].instance.private_dir == orig_private_dir
        assert (conv_id, "bash", "s1") not in reg._unresolved_keys
    finally:
        monkeypatch.undo()
        asyncio.run(reg.shutdown())


@_needs_tmux
@pytest.mark.parametrize("teardown_mode", ["close", "cleanup_conversation"])
def test_real_close_preserves_durable_private_dir_on_kill_server_timeout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    teardown_mode: str,
) -> None:
    """Real close() preserves durable private_dir, socket, and manifest on kill-server timeout."""
    state_dir = tmp_path / "terminal_state"
    conv_id = f"conv_durable_real_close_timeout_{teardown_mode}"
    spec = TerminalEnvSpec(command="bash")
    reg = TerminalRegistry(state_dir=state_dir)
    try:
        inst = asyncio.run(reg.launch(conv_id, "bash", "s1", spec, agent_accessible=True))
        private_dir = inst.private_dir
        socket_path = inst.socket_path
        marker_path = private_dir / registry_mod.DURABLE_TERMINAL_MARKER
        manifest_path = reg._manifest_path(conv_id, "bash", "s1")
        real_tmux = inst._tmux

        async def _hanging_kill_server(*args: str) -> None:
            if args == ("kill-server",):
                await asyncio.sleep(10.0)
            await real_tmux(*args)

        monkeypatch.setattr(inst, "_tmux", _hanging_kill_server)
        monkeypatch.setattr(registry_mod, "_CLOSE_TIMEOUT_S", 0.15)

        async def _run_timed_out_teardown() -> None:
            if teardown_mode == "close":
                assert await reg.close(conv_id, "bash", "s1") is True
            else:
                await reg.cleanup_conversation(conv_id)
            if inst._resource_cleanup_task is not None:
                await inst._resource_cleanup_task

        asyncio.run(_run_timed_out_teardown())

        # Private dir, socket, marker, manifest, and live tmux server must all survive.
        assert private_dir.is_dir()
        assert socket_path.exists()
        assert marker_path.is_file()
        assert manifest_path.is_file()
        assert registry_mod.probe_tmux_server_live_session(socket_path) == "alive"
        assert (conv_id, "bash", "s1") in reg._unresolved_keys

        # Restoring normal kill-server lets discovery re-adopt and then cleanly close the server.
        monkeypatch.undo()
        entries = reg.list_for_conversation(conv_id)
        assert len(entries) == 1
        assert entries[0].instance.private_dir == private_dir
        assert asyncio.run(reg.close(conv_id, "bash", "s1")) is True
        assert not private_dir.exists()
        assert not manifest_path.exists()
        assert registry_mod.probe_tmux_server_live_session(socket_path) == "dead"
    finally:
        monkeypatch.undo()
        asyncio.run(reg.shutdown())


@_needs_tmux
@pytest.mark.parametrize("teardown_mode", ["close", "cleanup_conversation"])
def test_transfer_rechecks_closing_destination_under_manifest_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    teardown_mode: str,
) -> None:
    """Transfer paused before _manifest_lock must not touch a closing destination's manifest."""
    state_dir = tmp_path / "terminal_state"
    src_conv = f"conv_transfer_race_src_{teardown_mode}"
    dst_conv = f"conv_transfer_race_dst_{teardown_mode}"
    spec = TerminalEnvSpec(command="bash")
    reg = TerminalRegistry(state_dir=state_dir)
    transfer_paused = threading.Event()
    resume_transfer = threading.Event()
    teardown_in_flight = threading.Event()
    release_teardown = threading.Event()
    try:
        src_inst = asyncio.run(reg.launch(src_conv, "bash", "s1", spec, agent_accessible=True))
        src_manifest = reg._manifest_path(src_conv, "bash", "s1")
        src_marker = src_inst.private_dir / registry_mod.DURABLE_TERMINAL_MARKER

        paused_once = False
        real_manifest_path = reg._manifest_path

        def _pausing_manifest_path(
            conversation_id: str, terminal_name: str, session_key: str
        ) -> Path:
            nonlocal paused_once
            path = real_manifest_path(conversation_id, terminal_name, session_key)
            if not paused_once and conversation_id == dst_conv:
                paused_once = True
                transfer_paused.set()
                assert resume_transfer.wait(5.0)
            return path

        monkeypatch.setattr(reg, "_manifest_path", _pausing_manifest_path)

        transfer_results: list[bool] = []
        transfer_errors: list[BaseException] = []

        def _run_transfer() -> None:
            try:
                transfer_results.append(reg.transfer(src_conv, dst_conv, "bash", "s1"))
            except BaseException as exc:  # pragma: no cover - surfaced by assertion below
                transfer_errors.append(exc)

        transfer_thread = threading.Thread(target=_run_transfer)
        transfer_thread.start()
        assert transfer_paused.wait(5.0)

        # While transfer is paused before _manifest_lock, destination launches and enters teardown.
        dst_inst = asyncio.run(reg.launch(dst_conv, "bash", "s1", spec, agent_accessible=True))
        dst_manifest = real_manifest_path(dst_conv, "bash", "s1")
        dst_manifest_before = dst_manifest.read_text(encoding="utf-8")
        assert json.loads(dst_manifest_before)["private_dir"] == str(dst_inst.private_dir)

        real_tmux = dst_inst._tmux

        async def _stalling_kill_server(*args: str) -> None:
            if args == ("kill-server",):
                teardown_in_flight.set()
                await asyncio.to_thread(release_teardown.wait, 5.0)
                raise TimeoutError("simulated kill-server timeout")
            await real_tmux(*args)

        monkeypatch.setattr(dst_inst, "_tmux", _stalling_kill_server)

        def _run_teardown() -> None:
            async def _inner() -> None:
                if teardown_mode == "close":
                    assert await reg.close(dst_conv, "bash", "s1") is True
                else:
                    await reg.cleanup_conversation(dst_conv)
                if dst_inst._resource_cleanup_task is not None:
                    await dst_inst._resource_cleanup_task

            asyncio.run(_inner())

        closer = threading.Thread(target=_run_teardown)
        closer.start()
        assert teardown_in_flight.wait(5.0)
        assert (dst_conv, "bash", "s1") in reg._closing_durable_keys

        # Resume transfer; it must recheck under _manifest_lock -> _lock and abort cleanly.
        resume_transfer.set()
        transfer_thread.join(5.0)
        assert not transfer_thread.is_alive()
        assert transfer_errors == []
        assert transfer_results == [False]

        # Destination manifest must remain completely untouched, and source must remain intact.
        assert dst_manifest.is_file()
        assert dst_manifest.read_text(encoding="utf-8") == dst_manifest_before
        assert reg.get(src_conv, "bash", "s1") is src_inst
        assert src_manifest.is_file()
        assert json.loads(src_marker.read_text(encoding="utf-8"))["conversation_id"] == src_conv

        release_teardown.set()
        closer.join(5.0)
        assert not closer.is_alive()

        # Restoring normal kill-server lets discovery re-adopt the surviving terminal for cleanup.
        monkeypatch.undo()
        entries = reg.list_for_conversation(dst_conv)
        assert len(entries) == 1
        assert entries[0].instance.private_dir == dst_inst.private_dir
    finally:
        resume_transfer.set()
        release_teardown.set()
        monkeypatch.undo()
        asyncio.run(reg.shutdown())


@_needs_tmux
def test_transfer_rechecks_occupied_destination_under_manifest_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Transfer paused before _manifest_lock returns False if destination becomes occupied."""
    state_dir = tmp_path / "terminal_state"
    src_conv = "conv_transfer_occupied_src"
    dst_conv = "conv_transfer_occupied_dst"
    spec = TerminalEnvSpec(command="bash")
    reg = TerminalRegistry(state_dir=state_dir)
    transfer_paused = threading.Event()
    resume_transfer = threading.Event()
    try:
        src_inst = asyncio.run(reg.launch(src_conv, "bash", "s1", spec, agent_accessible=True))
        src_manifest = reg._manifest_path(src_conv, "bash", "s1")
        src_marker = src_inst.private_dir / registry_mod.DURABLE_TERMINAL_MARKER
        src_manifest_before = src_manifest.read_text(encoding="utf-8")
        src_marker_before = src_marker.read_text(encoding="utf-8")

        paused_once = False
        real_manifest_path = reg._manifest_path

        def _pausing_manifest_path(
            conversation_id: str, terminal_name: str, session_key: str
        ) -> Path:
            nonlocal paused_once
            path = real_manifest_path(conversation_id, terminal_name, session_key)
            if not paused_once and conversation_id == dst_conv:
                paused_once = True
                transfer_paused.set()
                assert resume_transfer.wait(5.0)
            return path

        monkeypatch.setattr(reg, "_manifest_path", _pausing_manifest_path)

        transfer_results: list[bool] = []
        transfer_errors: list[BaseException] = []

        def _run_transfer() -> None:
            try:
                transfer_results.append(reg.transfer(src_conv, dst_conv, "bash", "s1"))
            except BaseException as exc:  # pragma: no cover - surfaced by assertion below
                transfer_errors.append(exc)

        transfer_thread = threading.Thread(target=_run_transfer)
        transfer_thread.start()
        assert transfer_paused.wait(5.0)

        # While transfer is paused before _manifest_lock, launch a durable terminal at destination.
        dst_inst = asyncio.run(reg.launch(dst_conv, "bash", "s1", spec, agent_accessible=True))
        dst_manifest = real_manifest_path(dst_conv, "bash", "s1")
        dst_marker = dst_inst.private_dir / registry_mod.DURABLE_TERMINAL_MARKER
        dst_manifest_before = dst_manifest.read_text(encoding="utf-8")
        dst_marker_before = dst_marker.read_text(encoding="utf-8")

        resume_transfer.set()
        transfer_thread.join(5.0)
        assert not transfer_thread.is_alive()
        assert transfer_errors == []
        assert transfer_results == [False]

        assert reg.get(src_conv, "bash", "s1") is src_inst
        assert reg.get(dst_conv, "bash", "s1") is dst_inst
        assert src_manifest.is_file()
        assert src_manifest.read_text(encoding="utf-8") == src_manifest_before
        assert src_marker.is_file()
        assert src_marker.read_text(encoding="utf-8") == src_marker_before
        assert dst_manifest.is_file()
        assert dst_manifest.read_text(encoding="utf-8") == dst_manifest_before
        assert dst_marker.is_file()
        assert dst_marker.read_text(encoding="utf-8") == dst_marker_before
    finally:
        resume_transfer.set()
        monkeypatch.undo()
        asyncio.run(reg.shutdown())
