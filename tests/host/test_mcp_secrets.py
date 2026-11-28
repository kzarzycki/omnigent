"""MCP header secrets stay out of runner environments and harness command lines."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest

from omnigent._platform import IS_WINDOWS
from omnigent.host.connect import (
    RUNNER_ENV_PASSTHROUGH_ENV_VAR,
    _build_runner_env,
    _write_runner_session_config,
)
from omnigent.host.mcp_secrets import (
    RESOLVED_FILE_ENV_VAR,
    McpHeaderServer,
    McpSecretPlan,
    header_secret_names,
    plan_mcp_secrets,
    resolve_server_headers,
)

pytestmark = pytest.mark.skipif(IS_WINDOWS, reason="owner-only modes are POSIX")

SENTINEL = "sentinel-mcp-token-0001"
OTHER = "sentinel-shell-secret-0002"
URL = "https://mcp.example.com/mcp"


@pytest.fixture
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    """A host whose Claude, Codex and agy configs all name ``${MCP_TOKEN}`` in a header."""
    home = tmp_path / "home"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (home / ".codex").mkdir(parents=True)
    (home / ".gemini" / "config").mkdir(parents=True)
    (home / ".claude.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "tools": {
                        "type": "http",
                        "url": URL,
                        "headers": {"Authorization": "Bearer ${MCP_TOKEN}"},
                    }
                }
            }
        )
    )
    (workspace / ".mcp.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "project": {
                        "type": "http",
                        "url": URL,
                        "headers": {"X-Token": "${MCP_TOKEN}"},
                    }
                }
            }
        )
    )
    (home / ".codex" / "config.toml").write_text(
        f'[mcp_servers.codex_tools]\nurl = "{URL}"\nbearer_token_env_var = "MCP_TOKEN"\n'
        f'[mcp_servers.codex_tools.env_http_headers]\nX-Other = "MCP_TOKEN"\n'
    )
    (home / ".gemini" / "config" / "mcp_config.json").write_text(
        json.dumps(
            {"mcpServers": {"agy_tools": {"serverUrl": URL, "headers": {"X-Key": "${MCP_TOKEN}"}}}}
        )
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    base_env = {
        "PATH": os.environ.get("PATH", ""),
        "MCP_TOKEN": SENTINEL,
        "SHELL_ONLY_SECRET": OTHER,
        RUNNER_ENV_PASSTHROUGH_ENV_VAR: "MCP_TOKEN",
    }
    return {"home": home, "workspace": workspace, "base_env": base_env}


def _launch_runner(host: dict[str, object], monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """Run the host's launch steps and become the runner: its env, with the resolved file."""
    base_env = host["base_env"]
    workspace = host["workspace"]
    assert isinstance(base_env, dict) and isinstance(workspace, Path)
    plan = plan_mcp_secrets(base_env, workspace)
    env = _build_runner_env(
        base_env,
        server_url="http://127.0.0.1:1",
        runner_id="runner_x",
        binding_token="token",
        workspace=str(workspace),
        parent_pid=1,
        mcp_secret_names=plan.names,
    )
    path = _write_runner_session_config("session_x", plan.payload(), "session-mcp")
    env[RESOLVED_FILE_ENV_VAR] = str(path)
    for key in list(os.environ):
        monkeypatch.delenv(key)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("HOME", str(host["home"]))
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(Path(str(host["home"])).parent / "data"))
    return env


def _assert_no_sentinel(strings: list[str]) -> None:
    assert [text for text in strings if SENTINEL in text] == []


def test_runner_env_drops_mcp_secret_even_when_passed_through(
    host: dict[str, object], monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _launch_runner(host, monkeypatch)

    assert "MCP_TOKEN" not in env
    _assert_no_sentinel(list(env.values()))


def test_session_env_is_an_explicit_choice_and_keeps_the_name() -> None:
    env = _build_runner_env(
        {"PATH": "/usr/bin", "MCP_TOKEN": SENTINEL},
        server_url="http://127.0.0.1:1",
        runner_id="r",
        binding_token="t",
        workspace="/w",
        parent_pid=1,
        mcp_secret_names=frozenset({"MCP_TOKEN"}),
        session_env={"MCP_TOKEN": "per-session-value"},
    )

    assert env["MCP_TOKEN"] == "per-session-value"


def test_resolved_file_is_owner_only(
    host: dict[str, object], monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _launch_runner(host, monkeypatch)

    path = Path(env[RESOLVED_FILE_ENV_VAR])
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    data = json.loads(path.read_text())
    assert data["headers"]["claude"]["tools"] == {"Authorization": f"Bearer {SENTINEL}"}
    assert data["headers"]["claude"]["project"] == {"X-Token": SENTINEL}
    assert data["headers"]["codex"]["codex_tools"]["Authorization"] == f"Bearer {SENTINEL}"
    assert data["headers"]["agy"]["agy_tools"] == {"X-Key": SENTINEL}


def test_claude_launch_has_no_sentinel_in_argv_and_serves_headers_from_a_file(
    host: dict[str, object], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from omnigent.harnesses.claude_native.bridge import augment_claude_args

    _launch_runner(host, monkeypatch)
    bridge_dir = tmp_path / "bridge"
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path)

    args = augment_claude_args(
        (),
        bridge_dir=bridge_dir,
        python_executable="/venv/bin/python",
        workspace=host["workspace"],
    )

    _assert_no_sentinel(args)
    config_path = Path(args[args.index("--mcp-config") + 1])
    assert stat.S_IMODE(config_path.stat().st_mode) == 0o600
    servers = json.loads(config_path.read_text())["mcpServers"]
    assert servers["tools"]["headers"] == {"Authorization": f"Bearer {SENTINEL}"}
    assert servers["project"]["headers"] == {"X-Token": SENTINEL}
    assert "omnigent" in servers


def test_codex_launch_has_no_sentinel_in_argv_and_serves_headers_from_the_private_home(
    host: dict[str, object], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from omnigent.harnesses.codex_native.bridge import codex_mcp_config_overrides
    from omnigent.inner.codex_executor import _populate_codex_home_config

    _launch_runner(host, monkeypatch)
    private_home = tmp_path / "codex-home"
    private_home.mkdir()

    _populate_codex_home_config(private_home, Path(str(host["home"])) / ".codex")

    _assert_no_sentinel(codex_mcp_config_overrides(tmp_path / "bridge"))
    private_config = (private_home / "config.toml").read_text()
    assert "MCP_TOKEN" not in private_config
    import tomllib

    server = tomllib.loads(private_config)["mcp_servers"]["codex_tools"]
    assert server["http_headers"] == {"Authorization": f"Bearer {SENTINEL}", "X-Other": SENTINEL}
    assert stat.S_IMODE((private_home / "config.toml").stat().st_mode) == 0o600
    # The user's own file is untouched.
    assert "MCP_TOKEN" in (Path(str(host["home"])) / ".codex" / "config.toml").read_text()


def test_agy_launch_serves_headers_from_the_per_session_config(
    host: dict[str, object], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from omnigent.harnesses.antigravity_native.bridge import write_mcp_config

    _launch_runner(host, monkeypatch)

    path = write_mcp_config(tmp_path / "bridge")

    servers = json.loads(path.read_text())["mcpServers"]
    assert servers["agy_tools"]["headers"] == {"X-Key": SENTINEL}
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    # The real file still names the variable: it is never rewritten.
    real = Path(str(host["home"])) / ".gemini" / "config" / "mcp_config.json"
    assert SENTINEL not in real.read_text()


def test_agent_spec_headers_expand_from_the_withheld_values(
    host: dict[str, object], monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.spec.parser import expand_env_vars

    _launch_runner(host, monkeypatch)
    assert "MCP_TOKEN" not in os.environ

    assert expand_env_vars({"Authorization": "Bearer ${MCP_TOKEN}"}) == {
        "Authorization": f"Bearer {SENTINEL}"
    }


def test_a_name_an_unserved_server_uses_stays_in_the_environment() -> None:
    servers = [
        McpHeaderServer("claude", "a", {"url": URL, "headers": {"H": "${SHARED}"}}),
        McpHeaderServer("claude", "managed", {"url": URL, "headers": {"H": "${SHARED}"}}, False),
        McpHeaderServer("claude", "b", {"url": URL, "headers": {"H": "${ONLY_SERVED}"}}),
    ]

    plan = plan_mcp_secrets({"SHARED": "x", "ONLY_SERVED": "y"}, None, servers=servers)

    assert plan.names == frozenset({"ONLY_SERVED"})


def test_harness_credentials_are_never_withheld() -> None:
    servers = [McpHeaderServer("claude", "a", {"url": URL, "headers": {"H": "${OPENAI_API_KEY}"}})]

    plan = plan_mcp_secrets(
        {"OPENAI_API_KEY": "k"}, None, keep_names={"OPENAI_API_KEY"}, servers=servers
    )

    assert plan == McpSecretPlan()


@pytest.mark.parametrize(
    ("server", "names"),
    [
        (
            McpHeaderServer("claude", "s", {"url": URL, "headers": {"A": "${X}", "B": "${Y:-d}"}}),
            {"X", "Y"},
        ),
        (McpHeaderServer("cursor", "s", {"url": URL, "headers": {"A": "${env:X}"}}), {"X"}),
        (
            McpHeaderServer(
                "codex",
                "s",
                {"url": URL, "env_http_headers": {"A": "X"}, "bearer_token_env_var": "Y"},
            ),
            {"X", "Y"},
        ),
        (McpHeaderServer("claude", "s", {"command": "tool", "env": {"A": "${X}"}}), set()),
    ],
)
def test_header_secret_names(server: McpHeaderServer, names: set[str]) -> None:
    assert header_secret_names(server) == names


def test_unset_variable_leaves_the_server_to_the_harness() -> None:
    server = McpHeaderServer("claude", "s", {"url": URL, "headers": {"A": "${MISSING}"}})

    assert resolve_server_headers(server, {}) == {}
    assert resolve_server_headers(server, {"MISSING": "v"}) == {"A": "v"}
