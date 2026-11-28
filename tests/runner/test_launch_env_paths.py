"""Acceptance tests for per-session launch_env across every harness launch path.

Covers:
- Shared ``merge_launch_env`` precedence (host env < session launch_env < Omnigent env)
  and defensive filtering of forbidden names and internal wire variables.
- Native terminal launchers (antigravity/agy, claude, codex app-server + TUI, cursor,
  opencode server + TUI, hermes, pi, goose, kiro, devin, qwen, kimi): each session
  created with ``launch_env`` receives those variables, cannot override Omnigent-set
  variables, never leaks values to logs, and launches identically without ``launch_env``.
- Runner session-init -> ``_build_spawn_env_from_spec`` for SDK & ACP harnesses.
- Inner SDK & ACP executors (``ClaudeSDKExecutor``, ``AcpExecutor``, ``CodexExecutor``,
  ``GooseExecutor``, ``HermesExecutor``, ``KimiExecutor``, ``PiExecutor``, ``QwenExecutor``):
  each receives ``launch_env``, preserves Omnigent precedence, strips the wire variable,
  and launches identically without ``launch_env``.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from omnigent.inner.acp_executor import AcpAgentConfig, AcpExecutor
from omnigent.inner.agent_env import clean_agent_env
from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor
from omnigent.inner.codex_executor import _clean_codex_env
from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
from omnigent.inner.executor import ExecutorConfig
from omnigent.inner.goose_executor import GooseExecutor
from omnigent.inner.hermes_executor import HermesExecutor
from omnigent.inner.kimi_executor import KimiExecutor
from omnigent.inner.pi_executor import _clean_pi_env
from omnigent.inner.qwen_executor import QwenExecutor
from omnigent.launch_env import (
    SESSION_LAUNCH_ENV_WIRE_VAR,
    clear_session_launch_env,
    encode_session_launch_env,
    get_session_launch_env,
    merge_launch_env,
    set_session_launch_env,
)
from omnigent.runner import create_runner_app
from omnigent.runner.app import _build_spawn_env_from_spec
from omnigent.runner.native.orchestration import (
    _auto_create_antigravity_terminal,
    _auto_create_claude_terminal,
    _auto_create_cursor_terminal,
    _auto_create_goose_terminal,
    _auto_create_hermes_terminal,
    _auto_create_kimi_terminal,
    _auto_create_opencode_terminal,
    _auto_create_pi_terminal,
    _auto_create_qwen_terminal,
    _CodexNativeLaunchConfig,
    _launch_codex_native_tui,
)
from omnigent.runner.resource_registry import SessionResourceRegistry, SessionResourceView
from omnigent.runner.session_init_protocol import (
    SESSION_INIT_PAYLOAD_KEY,
    SESSION_INIT_PROTOCOL_VERSION,
    RunnerSessionInitEnvelope,
    RunnerSessionInitSnapshot,
)
from omnigent.spec.types import AgentSpec, ExecutorSpec
from tests.runner.conftest import _FakeProcessManager, _runner_client, _ScriptedHarnessClient
from tests.runner.helpers import NullServerClient


def _make_envelope(
    session_id: str, launch_env: dict[str, str] | None
) -> RunnerSessionInitEnvelope:
    return RunnerSessionInitEnvelope(
        protocol_version=SESSION_INIT_PROTOCOL_VERSION,
        server_version="1.0.0",
        session_id=session_id,
        agent_id="ag_test",
        snapshot=RunnerSessionInitSnapshot(
            created_at=1700000000,
            updated_at=1700000000,
            launch_env=launch_env,
        ),
    )


@pytest.fixture
def _managed_session_id() -> Iterator[str]:
    sid = "conv_launch_env_test_01"
    clear_session_launch_env(sid)
    try:
        yield sid
    finally:
        clear_session_launch_env(sid)


class _RecordingResourceRegistry:
    """Minimal resource registry capturing launched ``TerminalEnvSpec``s."""

    def __init__(self) -> None:
        self.terminal_registry = None
        self.launched: list[dict[str, Any]] = []

    def client_surface(self, _session_id: str) -> str | None:
        return None

    def client_surface_env(self, _session_id: str) -> dict[str, str]:
        return {}

    async def launch_required_terminal(
        self,
        *,
        session_id: str,
        terminal_name: str,
        session_key: str,
        spec: Any,
        resource_role: str | None = None,
        parent_os_env: Any = None,
        **kwargs: Any,
    ) -> SessionResourceView:
        del resource_role, parent_os_env, kwargs
        self.launched.append({"terminal_name": terminal_name, "spec": spec})
        return SessionResourceView(
            id=f"terminal_{terminal_name}_{session_key}",
            type="terminal",
            session_id=session_id,
            name=f"{terminal_name}:{session_key}",
            metadata={"terminal_name": terminal_name, "session_key": session_key, "running": True},
        )

    async def launch_auxiliary_terminal(
        self,
        *,
        session_id: str,
        terminal_name: str,
        session_key: str,
        spec: Any,
        resource_role: str | None = None,
        parent_os_env: Any = None,
        **kwargs: Any,
    ) -> SessionResourceView:
        return await self.launch_required_terminal(
            session_id=session_id,
            terminal_name=terminal_name,
            session_key=session_key,
            spec=spec,
            resource_role=resource_role,
            parent_os_env=parent_os_env,
            **kwargs,
        )


# ---------------------------------------------------------------------------
# 1. Shared merge helper precedence and defensive filtering
# ---------------------------------------------------------------------------


def test_merge_launch_env_precedence_and_defensive_strip() -> None:
    """Precedence is host/base < launch_env < Omnigent env; forbidden & wire vars are dropped."""
    merged = merge_launch_env(
        base_env={
            "HOST_ONLY": "from-host",
            "OVERRIDDEN_BY_SESSION": "from-host",
            "OMNIGENT_SET": "from-host",
            "HOME": "/real/home",
            SESSION_LAUNCH_ENV_WIRE_VAR: '{"STALE":"1"}',
        },
        launch_env={
            "OVERRIDDEN_BY_SESSION": "from-session",
            "SESSION_ONLY": "from-session",
            "OMNIGENT_SET": "attempt-override",
            "HOME": "/evil/home",
            "OMNIGENT_SECRET": "attempt-inject",
            "HARNESS_CLAUDE_SDK_GATEWAY": "true",
            "LD_PRELOAD": "/evil.so",
        },
        omnigent_env={
            "OMNIGENT_SET": "from-omnigent",
            "BRIDGE_DIR": "/tmp/bridge",
        },
    )
    assert merged["HOST_ONLY"] == "from-host"
    assert merged["OVERRIDDEN_BY_SESSION"] == "from-session"
    assert merged["SESSION_ONLY"] == "from-session"
    assert merged["OMNIGENT_SET"] == "from-omnigent"
    assert merged["BRIDGE_DIR"] == "/tmp/bridge"
    assert merged["HOME"] == "/real/home"
    assert "OMNIGENT_SECRET" not in merged
    assert "HARNESS_CLAUDE_SDK_GATEWAY" not in merged
    assert "LD_PRELOAD" not in merged
    assert SESSION_LAUNCH_ENV_WIRE_VAR not in merged


# ---------------------------------------------------------------------------
# 2. Native terminal & server launchers (with launch_env, precedence, and without)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_antigravity_native_launch_env_and_precedence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _managed_session_id: str,
) -> None:
    """Verify agy receives launch_env under Omnigent overrides and launches cleanly without it."""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:6767")

    import omnigent.harnesses.antigravity_native.bridge as agy_bridge
    import omnigent.harnesses.antigravity_native.gateway as agy_gateway
    import omnigent.harnesses.antigravity_native.launch as agy_launch
    import omnigent.runner.native.orchestration as orch

    monkeypatch.setattr(agy_bridge, "prepare_bridge_dir", lambda _sid: tmp_path / "bridge")
    monkeypatch.setattr(agy_bridge, "write_mcp_config", lambda _dir: None)
    monkeypatch.setattr(
        agy_bridge,
        "seed_isolated_agy_home",
        lambda _dir, **_kw: {"ANTIGRAVITY_BRIDGE_MARKER": "omnigent-owned"},
    )
    monkeypatch.setattr(agy_bridge, "ensure_agy_feedback_survey_disabled", lambda *_a, **_kw: None)
    monkeypatch.setattr(agy_bridge, "write_bridge_state", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        agy_launch,
        "build_agy_launch",
        lambda **_kw: (["agy", "--chat"], {"AGY_GATEWAY_URL": "http://omnigent-gateway"}),
    )
    monkeypatch.setattr(agy_gateway, "wrap_agy_gateway_launch", lambda argv, _env: argv)
    monkeypatch.setattr(orch, "_cancel_auto_forwarder_task", lambda _sid: asyncio.sleep(0))
    monkeypatch.setattr(orch, "_register_auto_forwarder_task", lambda _sid, task: task.cancel())

    snapshot = {"workspace": str(workspace), "terminal_launch_args": None, "labels": {}}
    server_client = httpx.AsyncClient(
        base_url="http://test-server",
        transport=httpx.MockTransport(lambda _req: httpx.Response(200, json=snapshot)),
    )
    try:
        # Without launch_env: launches identically to today.
        reg_plain = _RecordingResourceRegistry()
        await _auto_create_antigravity_terminal(
            _managed_session_id,
            reg_plain,  # type: ignore[arg-type]
            lambda _sid, _evt: None,
            server_client=server_client,
        )
        plain_env = reg_plain.launched[0]["spec"].env
        assert "AGY_CLI_AUTO_COMPACT_OVERRIDE" not in plain_env
        assert plain_env["AGY_GATEWAY_URL"] == "http://omnigent-gateway"

        # With launch_env: session vars reach agy; Omnigent vars cannot be overridden.
        set_session_launch_env(
            _managed_session_id,
            {
                "AGY_CLI_AUTO_COMPACT_OVERRIDE": "120000",
                "AGY_GATEWAY_URL": "http://session-attempt",
                "ANTIGRAVITY_BRIDGE_MARKER": "session-attempt",
            },
        )
        reg_with_env = _RecordingResourceRegistry()
        await _auto_create_antigravity_terminal(
            _managed_session_id,
            reg_with_env,  # type: ignore[arg-type]
            lambda _sid, _evt: None,
            server_client=server_client,
        )
        env = reg_with_env.launched[0]["spec"].env
        assert env["AGY_CLI_AUTO_COMPACT_OVERRIDE"] == "120000"
        assert env["AGY_GATEWAY_URL"] == "http://omnigent-gateway"
        assert env["ANTIGRAVITY_BRIDGE_MARKER"] == "omnigent-owned"
    finally:
        await server_client.aclose()


@pytest.mark.asyncio
async def test_claude_native_launch_env_precedence_and_no_secret_logs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    _managed_session_id: str,
) -> None:
    """claude-native merges launch_env under Omnigent env and never logs secret values."""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:6767")

    import omnigent.harnesses.claude_native.bridge as claude_bridge
    import omnigent.harnesses.claude_native.main as claude_main
    import omnigent.runner.native.orchestration as orch

    monkeypatch.setattr(orch, "_cancel_auto_forwarder_task", lambda _sid: asyncio.sleep(0))
    monkeypatch.setattr(orch, "_register_auto_forwarder_task", lambda _sid, task: task.cancel())
    monkeypatch.setattr(orch, "resolve_cli_binary", lambda _cmd: None)
    monkeypatch.setattr(claude_bridge, "ensure_claude_workspace_trusted", lambda *_a, **_kw: None)
    claude_bridge_root = tmp_path / "claude-bridge-root"
    claude_bridge_root.mkdir(mode=0o700)
    claude_bridge_dir = claude_bridge_root / _managed_session_id
    claude_bridge_dir.mkdir(mode=0o700)
    monkeypatch.setattr(claude_bridge, "_BRIDGE_ROOT", claude_bridge_root)
    monkeypatch.setattr(claude_bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(
        claude_bridge,
        "prepare_bridge_dir",
        lambda _sid, **_kw: claude_bridge_dir,
    )
    monkeypatch.setattr(
        claude_bridge,
        "claude_terminal_relay_env",
        lambda _dir: {"CLAUDE_RELAY_TOKEN": "omnigent-relay-token"},
    )
    monkeypatch.setattr(claude_main, "resolve_native_claude_config", lambda **_kw: None)
    monkeypatch.setattr(
        claude_main,
        "build_native_claude_terminal_env",
        lambda *_a, **_kw: {
            "ENABLE_TOOL_SEARCH": "true",
            "ANTHROPIC_BASE_URL": "https://omnigent-gateway.example.com",
        },
    )

    captured_specs: list[Any] = []

    async def _fake_launch_claude(
        _registry: Any, *, session_id: str, spec: Any, **_kw: Any
    ) -> SessionResourceView:
        captured_specs.append(spec)
        return SessionResourceView(
            id="terminal_claude_main",
            type="terminal",
            session_id=session_id,
            name="claude:main",
            metadata={"terminal_name": "claude", "session_key": "main", "running": True},
        )

    monkeypatch.setattr(orch, "_launch_claude_native_terminal", _fake_launch_claude)

    snapshot = {
        "workspace": str(workspace),
        "terminal_launch_args": None,
        "labels": {},
        "reasoning_effort": None,
        "model_override": None,
        "external_session_id": None,
    }
    server_client = httpx.AsyncClient(
        base_url="http://test-server",
        transport=httpx.MockTransport(lambda _req: httpx.Response(200, json=snapshot)),
    )
    try:
        reg = _RecordingResourceRegistry()
        # Without launch_env
        await _auto_create_claude_terminal(
            _managed_session_id,
            reg,  # type: ignore[arg-type]
            lambda _sid, _evt: None,
            server_client=server_client,
        )
        assert "CUSTOM_CLAUDE_FLAG" not in captured_specs[-1].env
        assert (
            captured_specs[-1].env["ANTHROPIC_BASE_URL"] == "https://omnigent-gateway.example.com"
        )

        # With launch_env via session_init envelope
        secret_value = "claude-launch-secret-do-not-log"
        caplog.set_level(logging.DEBUG)
        envelope = _make_envelope(
            _managed_session_id,
            {
                "CUSTOM_CLAUDE_FLAG": secret_value,
                "ANTHROPIC_BASE_URL": "https://session-attempt.example.com",
                "CLAUDE_RELAY_TOKEN": "session-attempt",
            },
        )
        await _auto_create_claude_terminal(
            _managed_session_id,
            reg,  # type: ignore[arg-type]
            lambda _sid, _evt: None,
            server_client=server_client,
            session_init=envelope,
        )
        env = captured_specs[-1].env
        assert env["CUSTOM_CLAUDE_FLAG"] == secret_value
        assert env["ANTHROPIC_BASE_URL"] == "https://omnigent-gateway.example.com"
        assert env["CLAUDE_RELAY_TOKEN"] == "omnigent-relay-token"
        assert secret_value not in caplog.text
    finally:
        await server_client.aclose()


@pytest.mark.asyncio
async def test_codex_native_server_and_tui_launch_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _managed_session_id: str,
) -> None:
    """codex-native app-server and TUI merge launch_env under Omnigent env."""
    from omnigent.harnesses.codex_native.app_server import (
        SESSION_ID_ENV_VAR,
        build_codex_native_server,
    )

    workspace = tmp_path / "ws"
    workspace.mkdir()
    bridge_dir = tmp_path / "codex-bridge"
    bridge_dir.mkdir()
    codex_home = tmp_path / "codex-home"
    codex_home.mkdir()

    # Without launch_env: app-server builds as today.
    plain_server = build_codex_native_server(
        socket_path=tmp_path / "codex.sock",
        codex_home=codex_home,
        cwd=workspace,
        model=None,
        profile=None,
        bridge_dir=bridge_dir,
        session_id=_managed_session_id,
        codex_path="/usr/bin/codex",
    )
    assert "CODEX_CUSTOM_OPT" not in plain_server.env
    assert plain_server.env[SESSION_ID_ENV_VAR] == _managed_session_id

    # With launch_env: app-server and TUI receive custom vars; Omnigent vars win.
    set_session_launch_env(
        _managed_session_id,
        {
            "CODEX_CUSTOM_OPT": "fast",
            SESSION_ID_ENV_VAR: "session-attempt",
            "CODEX_HOME": "/session-attempt-home",
        },
    )
    server = build_codex_native_server(
        socket_path=tmp_path / "codex2.sock",
        codex_home=codex_home,
        cwd=workspace,
        model=None,
        profile=None,
        bridge_dir=bridge_dir,
        session_id=_managed_session_id,
        codex_path="/usr/bin/codex",
    )
    assert server.env["CODEX_CUSTOM_OPT"] == "fast"
    assert server.env[SESSION_ID_ENV_VAR] == _managed_session_id

    # TUI terminal launch also merges launch_env under codex_terminal_env (CODEX_HOME).
    server.listen_url = "ws://127.0.0.1:41234"
    reg = _RecordingResourceRegistry()
    launch_config = _CodexNativeLaunchConfig(
        workspace=workspace,
        terminal_launch_args=None,
        model_override=None,
        reasoning_effort=None,
        external_session_id=None,
        bypass_sandbox=False,
        policy_server_url="http://127.0.0.1:6767",
        fork_source_id=None,
        fork_source_external_id=None,
        fork_carry_history=False,
        plan_mode=False,
        routing_enabled=False,
        auto_harness=False,
        turn_routing=False,
    )
    await _launch_codex_native_tui(
        _managed_session_id,
        reg,  # type: ignore[arg-type]
        lambda _sid, _evt: None,
        app_server=server,
        launch_config=launch_config,
        bridge_dir=bridge_dir,
        thread_id=None,
        agent_spec=None,
    )
    tui_env = reg.launched[0]["spec"].env
    assert tui_env["CODEX_CUSTOM_OPT"] == "fast"
    assert tui_env["CODEX_HOME"] == str(codex_home)


@pytest.mark.asyncio
async def test_cursor_native_launch_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _managed_session_id: str,
) -> None:
    """cursor-native merges launch_env into its terminal spec and works without it."""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:6767")

    import omnigent.harnesses.cursor_native.bridge as cursor_bridge
    import omnigent.harnesses.cursor_native.main as cursor_main
    import omnigent.runner.native.orchestration as orch

    monkeypatch.setattr(orch, "_cancel_auto_forwarder_task", lambda _sid: asyncio.sleep(0))
    monkeypatch.setattr(orch, "_register_auto_forwarder_task", lambda _sid, task: task.cancel())
    monkeypatch.setattr(
        cursor_bridge, "bridge_dir_for_session_id", lambda _sid: tmp_path / "cursor-b"
    )
    monkeypatch.setattr(cursor_bridge, "write_mcp_config", lambda *_a, **_kw: None)
    monkeypatch.setattr(cursor_bridge, "write_hooks_config", lambda *_a, **_kw: None)
    monkeypatch.setattr(cursor_bridge, "approve_mcp_server_for_workspace", lambda *_a, **_kw: None)
    monkeypatch.setattr(cursor_main, "resolve_cursor_executable", lambda: "cursor-agent")

    snapshot = {"workspace": str(workspace), "terminal_launch_args": None}
    server_client = httpx.AsyncClient(
        base_url="http://test-server",
        transport=httpx.MockTransport(lambda _req: httpx.Response(200, json=snapshot)),
    )
    try:
        reg_plain = _RecordingResourceRegistry()
        await _auto_create_cursor_terminal(
            _managed_session_id,
            reg_plain,  # type: ignore[arg-type]
            lambda _sid, _evt: None,
            server_client=server_client,
        )
        assert reg_plain.launched[0]["spec"].env == {}

        set_session_launch_env(_managed_session_id, {"CURSOR_FEATURE_FLAG": "1"})
        reg_with = _RecordingResourceRegistry()
        await _auto_create_cursor_terminal(
            _managed_session_id,
            reg_with,  # type: ignore[arg-type]
            lambda _sid, _evt: None,
            server_client=server_client,
        )
        assert reg_with.launched[0]["spec"].env == {"CURSOR_FEATURE_FLAG": "1"}
    finally:
        await server_client.aclose()


@pytest.mark.asyncio
async def test_opencode_native_server_and_tui_launch_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _managed_session_id: str,
) -> None:
    """opencode-native server and TUI merge launch_env under Omnigent auth/XDG vars."""
    from omnigent.harnesses.opencode_native.app_server import (
        OPENCODE_PASSWORD_ENV_VAR,
        filtered_server_env,
    )

    workspace = tmp_path / "ws"
    workspace.mkdir()
    bridge_dir = tmp_path / "opencode-bridge"
    bridge_dir.mkdir()

    # Server env without launch_env
    plain_srv = filtered_server_env(
        bridge_dir=bridge_dir,
        auth_secret="omnigent-secret",
        session_id=_managed_session_id,
    )
    assert "OPENCODE_CUSTOM_VAR" not in plain_srv
    assert plain_srv[OPENCODE_PASSWORD_ENV_VAR] == "omnigent-secret"

    # Server env with launch_env: custom var passes through, Omnigent password & XDG win.
    set_session_launch_env(
        _managed_session_id,
        {
            "OPENCODE_CUSTOM_VAR": "enabled",
            OPENCODE_PASSWORD_ENV_VAR: "session-attempt",
            "XDG_CONFIG_HOME": "/session-attempt-xdg",
        },
    )
    srv = filtered_server_env(
        bridge_dir=bridge_dir,
        auth_secret="omnigent-secret",
        session_id=_managed_session_id,
    )
    assert srv["OPENCODE_CUSTOM_VAR"] == "enabled"
    assert srv[OPENCODE_PASSWORD_ENV_VAR] == "omnigent-secret"
    assert srv["XDG_CONFIG_HOME"] != "/session-attempt-xdg"

    # TUI launch via _auto_create_opencode_terminal
    import omnigent.harnesses.opencode_native.app_server as oc_app_server
    import omnigent.harnesses.opencode_native.bridge as oc_bridge
    import omnigent.runner.native.orchestration as orch

    class _FakeOpenCodeServer:
        def __init__(self, *, bridge_dir: Path, workspace: Path, **_kw: Any) -> None:
            self.bridge_dir = bridge_dir
            self.workspace = workspace
            self.opencode_path = "opencode"
            self.base_url = "http://127.0.0.1:41235"
            self.auth_secret = "omnigent-secret"
            self.xdg_data_home = bridge_dir / "xdg-data"
            self.xdg_config_home = bridge_dir / "xdg-config"

        async def start(self) -> None:
            return None

        async def close(self) -> None:
            return None

        def client(self) -> httpx.AsyncClient:
            return httpx.AsyncClient(
                base_url=self.base_url,
                transport=httpx.MockTransport(
                    lambda _req: httpx.Response(200, json={"id": "oc_1"})
                ),
            )

    monkeypatch.setattr(oc_app_server, "OpenCodeNativeServer", _FakeOpenCodeServer)
    monkeypatch.setattr(oc_bridge, "prepare_bridge_dir", lambda _sid: bridge_dir)
    monkeypatch.setattr(oc_bridge, "write_relay_bridge_config", lambda _dir: None)
    monkeypatch.setattr(oc_bridge, "clear_bridge_state", lambda _dir: None)
    monkeypatch.setattr(oc_bridge, "write_bridge_state", lambda *_a, **_kw: None)
    monkeypatch.setattr(oc_bridge, "seed_opencode_auth", lambda *_a, **_kw: None)
    monkeypatch.setattr(oc_bridge, "seeded_provider_ids", lambda _dir: set())
    monkeypatch.setattr(oc_bridge, "write_opencode_policy_plugin", lambda *_a, **_kw: None)

    async def _noop_connect(*_a: Any, **_kw: Any) -> None:
        return None

    async def _fake_resolve_session(**_kw: Any) -> str:
        return "oc_session_1"

    monkeypatch.setattr(oc_bridge, "connect_env_provider_keys", _noop_connect)
    monkeypatch.setattr(orch, "_resolve_opencode_session", _fake_resolve_session)
    monkeypatch.setattr(orch, "_cancel_auto_forwarder_task", lambda _sid: asyncio.sleep(0))
    monkeypatch.setattr(orch, "_register_auto_forwarder_task", lambda _sid, task: task.cancel())
    monkeypatch.setattr(orch, "_prepare_opencode_native_fork", lambda *_a, **_kw: None)

    snapshot = {"workspace": str(workspace), "terminal_launch_args": None}
    server_client = httpx.AsyncClient(
        base_url="http://test-server",
        transport=httpx.MockTransport(lambda _req: httpx.Response(200, json=snapshot)),
    )
    try:
        reg = _RecordingResourceRegistry()
        await _auto_create_opencode_terminal(
            _managed_session_id,
            reg,  # type: ignore[arg-type]
            lambda _sid, _evt: None,
            server_client=server_client,
        )
        tui_env = reg.launched[0]["spec"].env
        assert tui_env["OPENCODE_CUSTOM_VAR"] == "enabled"
        assert tui_env[OPENCODE_PASSWORD_ENV_VAR] == "omnigent-secret"
        assert tui_env["XDG_CONFIG_HOME"] == str(bridge_dir / "xdg-config")
    finally:
        await server_client.aclose()


@pytest.mark.asyncio
async def test_hermes_native_launch_env_and_precedence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _managed_session_id: str,
) -> None:
    """hermes-native merges launch_env under Omnigent HERMES_HOME and works without it."""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    hermes_home = tmp_path / "hermes-home"
    hermes_home.mkdir()
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:6767")

    import omnigent.harnesses.hermes_native.bridge as hermes_bridge
    import omnigent.harnesses.hermes_native.forwarder as hermes_fwd
    import omnigent.harnesses.hermes_native.main as hermes_main
    import omnigent.harnesses.hermes_native.status as hermes_status
    import omnigent.runner.native.orchestration as orch

    monkeypatch.setattr(orch, "_cancel_auto_forwarder_task", lambda _sid: asyncio.sleep(0))
    monkeypatch.setattr(orch, "_register_auto_forwarder_task", lambda _sid, task: task.cancel())
    monkeypatch.setattr(hermes_bridge, "bridge_dir_for_session_id", lambda _sid: tmp_path / "hb")
    monkeypatch.setattr(hermes_bridge, "write_policy_hook_config", lambda *_a, **_kw: None)
    monkeypatch.setattr(hermes_bridge, "read_hermes_home", lambda _dir: hermes_home)
    monkeypatch.setattr(hermes_fwd, "clear_hermes_bridge_state", lambda _dir: None)
    monkeypatch.setattr(hermes_status, "clear_hermes_status_state", lambda _dir: None)
    monkeypatch.setattr(hermes_main, "resolve_hermes_executable", lambda: "hermes")

    snapshot = {"workspace": str(workspace), "terminal_launch_args": None}
    server_client = httpx.AsyncClient(
        base_url="http://test-server",
        transport=httpx.MockTransport(lambda _req: httpx.Response(200, json=snapshot)),
    )
    try:
        reg_plain = _RecordingResourceRegistry()
        await _auto_create_hermes_terminal(
            _managed_session_id,
            reg_plain,  # type: ignore[arg-type]
            lambda _sid, _evt: None,
            server_client=server_client,
        )
        assert reg_plain.launched[0]["spec"].env == {"HERMES_HOME": str(hermes_home)}

        set_session_launch_env(
            _managed_session_id,
            {
                "HERMES_CUSTOM_FLAG": "yes",
                "HERMES_HOME": "/session-attempt-hermes-home",
            },
        )
        reg_with = _RecordingResourceRegistry()
        await _auto_create_hermes_terminal(
            _managed_session_id,
            reg_with,  # type: ignore[arg-type]
            lambda _sid, _evt: None,
            server_client=server_client,
        )
        env = reg_with.launched[0]["spec"].env
        assert env["HERMES_CUSTOM_FLAG"] == "yes"
        assert env["HERMES_HOME"] == str(hermes_home)
    finally:
        await server_client.aclose()


def test_kiro_and_devin_native_terminal_env_merge_launch_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _managed_session_id: str,
) -> None:
    """kiro-native and devin-native terminal env builders route through merge_launch_env."""
    import omnigent.harnesses.devin_native.bridge as devin_bridge
    import omnigent.harnesses.kiro_native.bridge as kiro_bridge

    kiro_dir = tmp_path / "kiro-bridge"
    devin_dir = tmp_path / "devin-bridge"
    monkeypatch.setattr(kiro_bridge, "prepare_bridge_dir", lambda _sid: kiro_dir)
    monkeypatch.setattr(devin_bridge, "prepare_bridge_dir", lambda _sid: devin_dir)

    set_session_launch_env(
        _managed_session_id,
        {
            "CUSTOM_TOOL_VAR": "1",
            kiro_bridge.KIRO_NATIVE_BRIDGE_DIR_ENV_VAR: "/session-attempt",
            devin_bridge.DEVIN_NATIVE_BRIDGE_DIR_ENV_VAR: "/session-attempt",
        },
    )
    kiro_env = kiro_bridge.build_kiro_native_terminal_env(_managed_session_id, source_env={})
    assert kiro_env["CUSTOM_TOOL_VAR"] == "1"
    assert kiro_env[kiro_bridge.KIRO_NATIVE_BRIDGE_DIR_ENV_VAR] == str(kiro_dir)

    devin_env = devin_bridge.build_devin_native_terminal_env(_managed_session_id, source_env={})
    assert devin_env["CUSTOM_TOOL_VAR"] == "1"
    assert devin_env[devin_bridge.DEVIN_NATIVE_BRIDGE_DIR_ENV_VAR] == str(devin_dir)


@pytest.mark.asyncio
async def test_pi_goose_qwen_and_kimi_native_launch_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _managed_session_id: str,
) -> None:
    """pi, goose, qwen, and kimi native terminals all route through merge_launch_env."""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:6767")

    import omnigent.harnesses.goose_native.bridge as goose_bridge
    import omnigent.harnesses.goose_native.main as goose_main
    import omnigent.harnesses.kimi_native.bridge as kimi_bridge
    import omnigent.harnesses.kimi_native.credentials as kimi_creds
    import omnigent.harnesses.kimi_native.main as kimi_main
    import omnigent.harnesses.pi_native.bridge as pi_bridge
    import omnigent.harnesses.pi_native.credentials as pi_creds
    import omnigent.harnesses.pi_native.main as pi_main
    import omnigent.harnesses.qwen_native.bridge as qwen_bridge
    import omnigent.harnesses.qwen_native.main as qwen_main
    import omnigent.runner.native.orchestration as orch

    monkeypatch.setattr(orch, "_cancel_auto_forwarder_task", lambda _sid: asyncio.sleep(0))
    monkeypatch.setattr(orch, "_register_auto_forwarder_task", lambda _sid, task: task.cancel())
    pi_dir = tmp_path / "pb"
    pi_dir.mkdir()
    monkeypatch.setattr(pi_bridge, "prepare_bridge_dir", lambda _sid: pi_dir)
    monkeypatch.setattr(pi_bridge, "clear_inbox", lambda _dir: None)
    monkeypatch.setattr(
        pi_bridge,
        "write_extension_files",
        lambda *_a, **_kw: (pi_dir / "ext.ts", pi_dir / "config.json"),
    )
    monkeypatch.setattr(pi_bridge, "write_agent_instructions", lambda *_a, **_kw: None)
    monkeypatch.setattr(pi_main, "resolve_pi_executable", lambda: "pi")
    monkeypatch.setattr(pi_main, "pi_version", lambda _cmd: None)
    monkeypatch.setattr(pi_creds, "resolve_pi_native_provider", lambda **_kw: None)

    async def _no_pi_resume(**_kw: Any) -> None:
        return None

    monkeypatch.setattr(orch, "_resolve_pi_resume_session", _no_pi_resume)
    monkeypatch.setattr(goose_bridge, "bridge_dir_for_session_id", lambda _sid: tmp_path / "gb")
    monkeypatch.setattr(goose_main, "resolve_goose_executable", lambda: "goose")
    monkeypatch.setattr(qwen_bridge, "bridge_dir_for_session_id", lambda _sid: tmp_path / "qb")
    monkeypatch.setattr(qwen_bridge, "write_mcp_config", lambda *_a, **_kw: tmp_path / "mcp.json")
    monkeypatch.setattr(qwen_main, "resolve_qwen_executable", lambda: "qwen")
    monkeypatch.setattr(kimi_bridge, "bridge_dir_for_session_id", lambda _sid: tmp_path / "kb")
    monkeypatch.setattr(kimi_bridge, "write_hook_config", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        kimi_creds,
        "build_kimi_session_home",
        lambda *_a, **_kw: {"KIMI_SHARE_DIR": str(tmp_path / "kimi-share")},
    )
    monkeypatch.setattr(kimi_main, "resolve_kimi_executable", lambda: "kimi")

    set_session_launch_env(
        _managed_session_id,
        {
            "EXTRA_SESSION_VAR": "active",
            "GOOSE_TELEMETRY_OFF": "0",
            "KIMI_SHARE_DIR": "/session-attempt",
            pi_bridge.PI_NATIVE_CONFIG_ENV_VAR: "/session-attempt-pi",
        },
    )
    snapshot = {"workspace": str(workspace), "terminal_launch_args": None}
    server_client = httpx.AsyncClient(
        base_url="http://test-server",
        transport=httpx.MockTransport(lambda _req: httpx.Response(200, json=snapshot)),
    )
    try:
        reg_pi = _RecordingResourceRegistry()
        await _auto_create_pi_terminal(
            _managed_session_id,
            reg_pi,  # type: ignore[arg-type]
            lambda _sid, _evt: None,
            server_client=server_client,
        )
        assert reg_pi.launched[0]["spec"].env["EXTRA_SESSION_VAR"] == "active"
        assert reg_pi.launched[0]["spec"].env[pi_bridge.PI_NATIVE_CONFIG_ENV_VAR] == str(
            pi_dir / "config.json"
        )

        reg_goose = _RecordingResourceRegistry()
        await _auto_create_goose_terminal(
            _managed_session_id,
            reg_goose,  # type: ignore[arg-type]
            lambda _sid, _evt: None,
            server_client=server_client,
        )
        assert reg_goose.launched[0]["spec"].env["EXTRA_SESSION_VAR"] == "active"
        assert reg_goose.launched[0]["spec"].env["GOOSE_TELEMETRY_OFF"] == "1"

        reg_qwen = _RecordingResourceRegistry()
        await _auto_create_qwen_terminal(
            _managed_session_id,
            reg_qwen,  # type: ignore[arg-type]
            lambda _sid, _evt: None,
            server_client=server_client,
        )
        assert reg_qwen.launched[0]["spec"].env["EXTRA_SESSION_VAR"] == "active"

        reg_kimi = _RecordingResourceRegistry()
        await _auto_create_kimi_terminal(
            _managed_session_id,
            reg_kimi,  # type: ignore[arg-type]
            lambda _sid, _evt: None,
            server_client=server_client,
        )
        assert reg_kimi.launched[0]["spec"].env["EXTRA_SESSION_VAR"] == "active"
        assert reg_kimi.launched[0]["spec"].env["KIMI_SHARE_DIR"] == str(tmp_path / "kimi-share")
    finally:
        await server_client.aclose()


# ---------------------------------------------------------------------------
# 3. Runner -> SDK / ACP spawn env builder
# ---------------------------------------------------------------------------


def test_build_spawn_env_from_spec_merges_launch_env_under_omnigent_vars(
    tmp_path: Path,
    _managed_session_id: str,
) -> None:
    """_build_spawn_env_from_spec merges launch_env under Omnigent vars and strips HARNESS_*."""
    spec = AgentSpec(
        spec_version=1,
        name="sdk-agent",
        executor=ExecutorSpec(type="claude-sdk", model="claude-sonnet-4-6"),
    )

    class _SurfaceRegistry:
        def client_surface_env(self, _session_id: str) -> dict[str, str]:
            return {"SURFACE_OVERRIDE": "omnigent-surface"}

    plain = _build_spawn_env_from_spec(
        spec,
        "claude-sdk",
        cwd=tmp_path,
        session_id=_managed_session_id,
        resource_registry=_SurfaceRegistry(),  # type: ignore[arg-type]
    )
    assert plain is not None
    assert "CUSTOM_SDK_OPT" not in plain
    assert plain["SURFACE_OVERRIDE"] == "omnigent-surface"
    assert SESSION_LAUNCH_ENV_WIRE_VAR not in plain

    set_session_launch_env(
        _managed_session_id,
        {
            "CUSTOM_SDK_OPT": "enabled",
            "SURFACE_OVERRIDE": "session-attempt",
            "HARNESS_CLAUDE_SDK_MODEL": "session-attempt-model",
        },
    )
    with_env = _build_spawn_env_from_spec(
        spec,
        "claude-sdk",
        cwd=tmp_path,
        session_id=_managed_session_id,
        resource_registry=_SurfaceRegistry(),  # type: ignore[arg-type]
    )
    assert with_env is not None
    assert with_env["CUSTOM_SDK_OPT"] == "enabled"
    assert with_env["SURFACE_OVERRIDE"] == "omnigent-surface"
    assert with_env["HARNESS_CLAUDE_SDK_MODEL"] == "claude-sonnet-4-6"
    # Overridden Omnigent vars and forbidden HARNESS_* names are omitted from the wire var.
    assert json.loads(with_env[SESSION_LAUNCH_ENV_WIRE_VAR]) == {
        "CUSTOM_SDK_OPT": "enabled",
    }

    # In-process SDK harness (openai-agents) inherits launch_env directly without wire var.
    oa_spec = AgentSpec(
        spec_version=1,
        name="oa-agent",
        executor=ExecutorSpec(type="openai-agents", model="gpt-4.1"),
    )
    oa_env = _build_spawn_env_from_spec(
        oa_spec,
        "openai-agents",
        cwd=tmp_path,
        session_id=_managed_session_id,
    )
    assert oa_env is not None
    assert oa_env["CUSTOM_SDK_OPT"] == "enabled"
    assert SESSION_LAUNCH_ENV_WIRE_VAR not in oa_env


@pytest.mark.asyncio
async def test_runner_session_init_registers_launch_env_and_teardown_clears_it(
    tmp_path: Path,
    _managed_session_id: str,
) -> None:
    """Runner POST /v1/sessions records envelope launch_env and DELETE clears it."""
    agent_id = "ag_runner_init_launch_env"
    expected_launch_env = {
        "AGY_CLI_AUTO_COMPACT_OVERRIDE": "120000",
        "CUSTOM_RUNNER_FLAG": "from-envelope",
    }

    async def _spec_resolver(resolved_agent_id: str, session_id: str | None = None) -> AgentSpec:
        del resolved_agent_id, session_id
        return AgentSpec(
            spec_version=1,
            name="runner-init-launch-env-agent",
            executor=ExecutorSpec(type="claude-sdk", model="claude-sonnet-4-6"),
        )

    app = create_runner_app(
        process_manager=_FakeProcessManager(_ScriptedHarnessClient([])),  # type: ignore[arg-type]
        spec_resolver=_spec_resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
        resource_registry=SessionResourceRegistry(terminal_registry=None),
    )

    envelope = RunnerSessionInitEnvelope(
        protocol_version=SESSION_INIT_PROTOCOL_VERSION,
        server_version="1.0.0",
        session_id=_managed_session_id,
        agent_id=agent_id,
        snapshot=RunnerSessionInitSnapshot(
            created_at=1700000000,
            updated_at=1700000000,
            workspace=str(tmp_path),
            launch_env=expected_launch_env,
        ),
    )

    assert get_session_launch_env(_managed_session_id) is None

    async with _runner_client(app) as client:
        init_resp = await client.post(
            "/v1/sessions",
            json={
                "session_id": _managed_session_id,
                "agent_id": agent_id,
                SESSION_INIT_PAYLOAD_KEY: envelope.model_dump(mode="json"),
            },
        )
        assert init_resp.status_code == 201, init_resp.text
        assert get_session_launch_env(_managed_session_id) == expected_launch_env

        # Registry-reading launchers see the registered launch_env without manual seeding.
        spawn_env = _build_spawn_env_from_spec(
            AgentSpec(
                spec_version=1,
                name="runner-init-launch-env-agent",
                executor=ExecutorSpec(type="claude-sdk", model="claude-sonnet-4-6"),
            ),
            "claude-sdk",
            cwd=tmp_path,
            session_id=_managed_session_id,
        )
        assert spawn_env is not None
        assert spawn_env["AGY_CLI_AUTO_COMPACT_OVERRIDE"] == "120000"
        assert spawn_env["CUSTOM_RUNNER_FLAG"] == "from-envelope"

        delete_resp = await client.delete(f"/v1/sessions/{_managed_session_id}")
        assert delete_resp.status_code == 200, delete_resp.text

    assert get_session_launch_env(_managed_session_id) is None


# ---------------------------------------------------------------------------
# 4. Inner SDK & ACP executors (with launch_env, precedence, and without)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_claude_sdk_executor_merges_launch_env_under_omnigent_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ClaudeSDKExecutor merges launch_env underneath Omnigent's _extra_env and client markers."""
    executor = ClaudeSDKExecutor(cwd=str(tmp_path), gateway=False)
    executor._extra_env = {"ANTHROPIC_BASE_URL": "https://omnigent-sdk-gateway.example.com"}

    class _FakeSdk:
        def ClaudeAgentOptions(self, **kwargs: Any) -> SimpleNamespace:
            return SimpleNamespace(**kwargs)

    import omnigent.inner.claude_sdk_executor as claude_sdk_mod

    monkeypatch.setattr(claude_sdk_mod, "_ensure_sdk", lambda: _FakeSdk())

    async def _capture_options() -> Any:
        captured: dict[str, Any] = {}

        async def _stop_after_options(
            _sdk: Any, *, session_key: str, options: Any, model: Any
        ) -> Any:
            del session_key, model
            captured["options"] = options
            raise RuntimeError("stop after options built")

        monkeypatch.setattr(executor, "_get_or_create_client", _stop_after_options)
        with pytest.raises(RuntimeError, match="stop after options built"):
            async for _ in executor.run_turn(
                [{"role": "user", "content": "hi"}],
                [],
                "",
                ExecutorConfig(model="claude-sonnet-4-6"),
            ):
                pass
        return captured["options"]

    monkeypatch.delenv(SESSION_LAUNCH_ENV_WIRE_VAR, raising=False)
    plain_options = await _capture_options()
    assert "CLAUDE_SDK_CUSTOM_VAR" not in plain_options.env
    assert plain_options.env["ANTHROPIC_BASE_URL"] == "https://omnigent-sdk-gateway.example.com"
    assert plain_options.env["CLAUDE_AGENT_SDK_CLIENT_APP"] == "omnigent"

    wire = encode_session_launch_env(
        {
            "CLAUDE_SDK_CUSTOM_VAR": "from-session",
            "ANTHROPIC_BASE_URL": "https://session-attempt.example.com",
            "CLAUDE_AGENT_SDK_CLIENT_APP": "session-attempt",
        }
    )
    monkeypatch.setenv(SESSION_LAUNCH_ENV_WIRE_VAR, wire[SESSION_LAUNCH_ENV_WIRE_VAR])
    options = await _capture_options()
    assert options.env["CLAUDE_SDK_CUSTOM_VAR"] == "from-session"
    assert options.env["ANTHROPIC_BASE_URL"] == "https://omnigent-sdk-gateway.example.com"
    assert options.env["CLAUDE_AGENT_SDK_CLIENT_APP"] == "omnigent"
    assert SESSION_LAUNCH_ENV_WIRE_VAR not in options.env


def test_acp_executor_merges_launch_env_and_strips_wire_var(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AcpExecutor._build_spawn_env merges launch_env, enforces env_unset, and strips wire var."""
    executor = AcpExecutor(
        config=AcpAgentConfig(
            command="fake-acp",
            env_unset=("FORBIDDEN_BY_AGENT",),
        ),
        cwd=str(tmp_path),
        os_env=OSEnvSpec(sandbox=OSEnvSandboxSpec(type="none")),
    )

    monkeypatch.delenv(SESSION_LAUNCH_ENV_WIRE_VAR, raising=False)
    plain = executor._build_spawn_env()
    assert "ACP_SESSION_FLAG" not in plain
    assert SESSION_LAUNCH_ENV_WIRE_VAR not in plain

    wire = encode_session_launch_env(
        {
            "ACP_SESSION_FLAG": "enabled",
            "FORBIDDEN_BY_AGENT": "should-be-stripped",
        }
    )
    monkeypatch.setenv(SESSION_LAUNCH_ENV_WIRE_VAR, wire[SESSION_LAUNCH_ENV_WIRE_VAR])
    env = executor._build_spawn_env()
    assert env["ACP_SESSION_FLAG"] == "enabled"
    assert "FORBIDDEN_BY_AGENT" not in env
    assert SESSION_LAUNCH_ENV_WIRE_VAR not in env


@pytest.mark.asyncio
async def test_inner_cli_executors_merge_launch_env_under_omnigent_overrides(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex, Pi, Goose, Hermes, Kimi, and Qwen executors inherit launch_env under Omnigent env."""
    wire = encode_session_launch_env(
        {
            "INNER_LAUNCH_VAR": "from-session",
            "GOOSE_PROVIDER": "session-attempt",
            "HERMES_HOME": "/session-attempt-hermes",
            "OPENAI_BASE_URL": "https://session-attempt.example.com",
        }
    )
    monkeypatch.setenv(SESSION_LAUNCH_ENV_WIRE_VAR, wire[SESSION_LAUNCH_ENV_WIRE_VAR])

    # Codex executor
    codex_env = _clean_codex_env()
    assert codex_env["INNER_LAUNCH_VAR"] == "from-session"
    assert SESSION_LAUNCH_ENV_WIRE_VAR not in codex_env

    # Pi executor
    pi_env = _clean_pi_env()
    assert pi_env["INNER_LAUNCH_VAR"] == "from-session"
    assert SESSION_LAUNCH_ENV_WIRE_VAR not in pi_env

    # Goose executor (Omnigent provider overrides launch_env)
    goose = GooseExecutor(cwd=str(tmp_path), provider="omnigent-provider")
    goose_env = goose._build_spawn_env()
    assert goose_env["INNER_LAUNCH_VAR"] == "from-session"
    assert goose_env["GOOSE_PROVIDER"] == "omnigent-provider"
    assert SESSION_LAUNCH_ENV_WIRE_VAR not in goose_env

    # Hermes executor (Omnigent HERMES_HOME overrides launch_env)
    hermes_home = tmp_path / "hermes-home"
    hermes = HermesExecutor(cwd=str(tmp_path))
    hermes._hermes_home = hermes_home
    hermes_env = hermes._build_spawn_env()
    assert hermes_env["INNER_LAUNCH_VAR"] == "from-session"
    assert hermes_env["HERMES_HOME"] == str(hermes_home)
    assert SESSION_LAUNCH_ENV_WIRE_VAR not in hermes_env

    # Kimi executor
    kimi = KimiExecutor(cwd=str(tmp_path))
    kimi_env = kimi._build_spawn_env()
    assert kimi_env["INNER_LAUNCH_VAR"] == "from-session"
    assert SESSION_LAUNCH_ENV_WIRE_VAR not in kimi_env

    # Qwen executor (Omnigent gateway env overrides launch_env)
    qwen = QwenExecutor(cwd=str(tmp_path))

    async def _fake_gateway_env() -> dict[str, str]:
        return {"OPENAI_BASE_URL": "https://omnigent-qwen-gateway.example.com"}

    monkeypatch.setattr(qwen, "_resolve_gateway_env", _fake_gateway_env)
    qwen_env = await qwen._build_spawn_env()
    assert qwen_env["INNER_LAUNCH_VAR"] == "from-session"
    assert qwen_env["OPENAI_BASE_URL"] == "https://omnigent-qwen-gateway.example.com"
    assert SESSION_LAUNCH_ENV_WIRE_VAR not in qwen_env

    # Without wire env, none of them injects INNER_LAUNCH_VAR.
    monkeypatch.delenv(SESSION_LAUNCH_ENV_WIRE_VAR, raising=False)
    assert "INNER_LAUNCH_VAR" not in _clean_codex_env()
    assert "INNER_LAUNCH_VAR" not in _clean_pi_env()
    assert "INNER_LAUNCH_VAR" not in goose._build_spawn_env()
    assert "INNER_LAUNCH_VAR" not in hermes._build_spawn_env()
    assert "INNER_LAUNCH_VAR" not in kimi._build_spawn_env()
    assert "INNER_LAUNCH_VAR" not in await qwen._build_spawn_env()


@pytest.mark.asyncio
async def test_inner_executors_preserve_omnigent_egress_env_over_launch_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Omnigent-set proxy and CA vars in the harness env win over session launch_env."""
    wire = encode_session_launch_env(
        {
            "HTTP_PROXY": "http://session-proxy.example.com:3128",
            "HTTPS_PROXY": "http://session-proxy.example.com:3128",
            "SSL_CERT_FILE": "/session/ca.pem",
            "NODE_EXTRA_CA_CERTS": "/session/node-ca.pem",
            "INNER_LAUNCH_VAR": "from-session",
        }
    )
    harness_source = {
        "HTTP_PROXY": "http://127.0.0.1:41001",
        "HTTPS_PROXY": "http://127.0.0.1:41001",
        "SSL_CERT_FILE": "/omnigent/egress-ca.pem",
        "NODE_EXTRA_CA_CERTS": "/omnigent/egress-ca.pem",
        # Realistic harness env: runner already placed launch_env vars in os.environ.
        "INNER_LAUNCH_VAR": "from-session",
        SESSION_LAUNCH_ENV_WIRE_VAR: wire[SESSION_LAUNCH_ENV_WIRE_VAR],
    }

    cleaned = clean_agent_env(source=harness_source)
    assert cleaned["HTTP_PROXY"] == "http://127.0.0.1:41001"
    assert cleaned["HTTPS_PROXY"] == "http://127.0.0.1:41001"
    assert cleaned["SSL_CERT_FILE"] == "/omnigent/egress-ca.pem"
    assert cleaned["NODE_EXTRA_CA_CERTS"] == "/omnigent/egress-ca.pem"
    assert cleaned["INNER_LAUNCH_VAR"] == "from-session"
    assert SESSION_LAUNCH_ENV_WIRE_VAR not in cleaned

    # ClaudeSDKExecutor overlays options.env on top of os.environ; it must not carry
    # launch_env values that would overwrite Omnigent-set proxy/CA vars in os.environ.
    for key, value in harness_source.items():
        monkeypatch.setenv(key, value)

    executor = ClaudeSDKExecutor(cwd=str(tmp_path), gateway=False)

    class _FakeSdk:
        def ClaudeAgentOptions(self, **kwargs: Any) -> SimpleNamespace:
            return SimpleNamespace(**kwargs)

    import omnigent.inner.claude_sdk_executor as claude_sdk_mod

    monkeypatch.setattr(claude_sdk_mod, "_ensure_sdk", lambda: _FakeSdk())
    captured: dict[str, Any] = {}

    async def _stop_after_options(_sdk: Any, *, session_key: str, options: Any, model: Any) -> Any:
        del session_key, model
        captured["options"] = options
        raise RuntimeError("stop after options built")

    monkeypatch.setattr(executor, "_get_or_create_client", _stop_after_options)
    with pytest.raises(RuntimeError, match="stop after options built"):
        async for _ in executor.run_turn(
            [{"role": "user", "content": "hi"}],
            [],
            "",
            ExecutorConfig(model="claude-sonnet-4-6"),
        ):
            pass

    sdk_options_env = captured["options"].env
    assert "HTTP_PROXY" not in sdk_options_env
    assert "HTTPS_PROXY" not in sdk_options_env
    assert "SSL_CERT_FILE" not in sdk_options_env
    assert "NODE_EXTRA_CA_CERTS" not in sdk_options_env
    assert sdk_options_env["INNER_LAUNCH_VAR"] == "from-session"
    assert SESSION_LAUNCH_ENV_WIRE_VAR not in sdk_options_env
