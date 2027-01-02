"""Tests for antigravity-native PreToolUse policy hook, permissions.deny, and version floor."""

from __future__ import annotations

import asyncio
import io
import json
import subprocess
from pathlib import Path
from typing import Any, cast
from unittest.mock import MagicMock

import httpx
import pytest

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.harnesses.antigravity_native import bridge as bridge_mod
from omnigent.harnesses.antigravity_native import hook as hook_mod
from omnigent.harnesses.antigravity_native import launch as launch_mod
from omnigent.spec.parser import parse
from omnigent.spec.types import AgentSpec, ExecutorSpec


def _write_relay_config(bridge_dir: Path, *, url: str = "http://127.0.0.1:43210") -> None:
    bridge_dir.mkdir(parents=True, exist_ok=True)
    (bridge_dir / "tool_relay.json").write_text(
        json.dumps({"url": url, "token": "relay-secret", "session_id": "conv_test"}),
        encoding="utf-8",
    )


def _run_hook_cli(
    monkeypatch: pytest.MonkeyPatch,
    stdin_text: str,
    argv: list[str],
) -> tuple[int, dict[str, object]]:
    stdout = io.StringIO()
    monkeypatch.setattr(hook_mod.sys, "stdin", io.StringIO(stdin_text))
    monkeypatch.setattr(hook_mod.sys, "stdout", stdout)
    rc = hook_mod.main(argv)
    parsed = json.loads(stdout.getvalue())
    assert isinstance(parsed, dict)
    return rc, parsed


def _make_response(payload: object, *, status_code: int = 200) -> httpx.Response:
    return httpx.Response(
        status_code,
        content=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )


# ── Hook CLI: ALLOW / DENY / ASK and fail-closed guarantees ───────────────────


@pytest.mark.parametrize(
    ("server_result", "server_reason", "expected_decision"),
    [
        ("POLICY_ACTION_ALLOW", "", "allow"),
        ("ALLOW", "permitted", "allow"),
        ("allow", "", "allow"),
        ("POLICY_ACTION_DENY", "blocked by policy", "deny"),
        ("DENY", "forbidden command", "deny"),
        ("deny", "nope", "deny"),
        ("POLICY_ACTION_ASK", "needs operator approval", "ask"),
        ("ASK", "confirm action", "ask"),
        ("ask", "", "ask"),
    ],
)
def test_hook_translates_server_verdicts_to_agy_protojson(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    server_result: str,
    server_reason: str,
    expected_decision: str,
) -> None:
    bridge_dir = tmp_path / "bridge"
    _write_relay_config(bridge_dir)
    captured: dict[str, object] = {}

    def fake_post(url, headers, eval_request, read_timeout, hook_label, reauth=None):
        captured["url"] = url
        captured["headers"] = headers
        captured["eval_request"] = eval_request
        return _make_response({"result": server_result, "reason": server_reason}), None

    monkeypatch.setattr(hook_mod, "post_relay_evaluate", fake_post)

    stdin_payload = json.dumps(
        {
            "toolCall": {
                "id": "toolu_01",
                "name": "run_command",
                "args": {"CommandLine": "git status"},
            },
            "cwd": "/workspace/example",
            "modelName": "gemini-2.5-pro",
            "hookEventName": "PreToolUse",
        }
    )
    rc, output = _run_hook_cli(monkeypatch, stdin_payload, ["--bridge-dir", str(bridge_dir)])

    assert rc == 0
    assert set(output.keys()) <= {"decision", "reason"}
    assert output["decision"] == expected_decision
    if expected_decision in ("deny", "ask"):
        assert isinstance(output.get("reason"), str) and output["reason"]
    if server_reason:
        assert output["reason"] == server_reason

    assert captured["url"] == "http://127.0.0.1:43210/policies/evaluate"
    assert captured["headers"] == {
        "Content-Type": "application/json",
        "Authorization": "Bearer relay-secret",
    }
    event = captured["eval_request"]["event"]  # type: ignore[index]
    assert event["type"] == "PHASE_TOOL_CALL"
    assert event["data"] == {"name": "run_command", "arguments": {"CommandLine": "git status"}}
    assert event["context"]["harness"] == "antigravity-native"
    assert event["context"]["cwd"] == "/workspace/example"
    assert event["context"]["model"] == "gemini-2.5-pro"
    assert event["context"]["tool_call_id"] == "toolu_01"


def test_hook_accepts_flat_payload_shape(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bridge_dir = tmp_path / "bridge"
    _write_relay_config(bridge_dir)
    monkeypatch.setattr(
        hook_mod,
        "post_relay_evaluate",
        lambda *_a, **_kw: (_make_response({"result": "POLICY_ACTION_ALLOW"}), None),
    )

    rc, output = _run_hook_cli(
        monkeypatch,
        json.dumps({"tool_name": "read_file", "tool_input": {"Path": "/tmp/a.txt"}}),
        ["--bridge-dir", str(bridge_dir)],
    )
    assert rc == 0
    assert output == {"decision": "allow"}


def test_hook_skips_relay_already_enforced_omnigent_mcp_tools(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bridge_dir = tmp_path / "bridge"
    called = False

    def should_not_call(*_a, **_kw):
        nonlocal called
        called = True
        return None, "unexpected"

    monkeypatch.setattr(hook_mod, "post_relay_evaluate", should_not_call)

    rc, output = _run_hook_cli(
        monkeypatch,
        json.dumps(
            {"toolCall": {"id": "t1", "name": "mcp__omnigent__sys_session_list", "args": {}}}
        ),
        ["--bridge-dir", str(bridge_dir)],
    )
    assert rc == 0
    assert output == {"decision": "allow"}
    assert not called


def test_hook_fails_closed_when_server_unreachable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bridge_dir = tmp_path / "bridge"
    _write_relay_config(bridge_dir)
    monkeypatch.setattr(
        hook_mod,
        "post_relay_evaluate",
        lambda *_a, **_kw: (None, "connection refused"),
    )

    rc, output = _run_hook_cli(
        monkeypatch,
        json.dumps(
            {"toolCall": {"id": "t1", "name": "run_command", "args": {"CommandLine": "ls"}}}
        ),
        ["--bridge-dir", str(bridge_dir)],
    )
    assert rc == 0
    assert output["decision"] == "deny"
    assert "connection refused" in str(output["reason"])


def test_hook_fails_closed_when_relay_config_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bridge_dir = tmp_path / "empty-bridge"
    bridge_dir.mkdir()

    rc, output = _run_hook_cli(
        monkeypatch,
        json.dumps({"toolCall": {"id": "t1", "name": "run_command", "args": {}}}),
        ["--bridge-dir", str(bridge_dir)],
    )
    assert rc == 0
    assert output["decision"] == "deny"
    assert "missing relay" in str(output["reason"]).lower()


@pytest.mark.parametrize(
    "bad_stdin",
    [
        "",
        "{not valid json",
        "[]",
        json.dumps({"toolCall": {}}),
        json.dumps({"toolCall": {"name": "run_command", "args": "not-an-object"}}),
    ],
    ids=["empty", "malformed-json", "non-object", "missing-tool-name", "non-object-args"],
)
def test_hook_fails_closed_on_malformed_stdin(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bad_stdin: str,
) -> None:
    bridge_dir = tmp_path / "bridge"
    _write_relay_config(bridge_dir)

    rc, output = _run_hook_cli(monkeypatch, bad_stdin, ["--bridge-dir", str(bridge_dir)])
    assert rc == 0
    assert output["decision"] == "deny"
    assert isinstance(output["reason"], str) and output["reason"]


def test_hook_fails_closed_on_unhandled_exception(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bridge_dir = tmp_path / "bridge"
    _write_relay_config(bridge_dir)

    def boom(*_a, **_kw):
        raise RuntimeError("unexpected crash")

    monkeypatch.setattr(hook_mod, "evaluate_pre_tool_use", boom)

    rc, output = _run_hook_cli(
        monkeypatch,
        json.dumps({"toolCall": {"name": "run_command", "args": {}}}),
        ["--bridge-dir", str(bridge_dir)],
    )
    assert rc == 0
    assert output["decision"] == "deny"
    assert "unexpected crash" in str(output["reason"])


def test_hook_fails_closed_when_bridge_dir_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(bridge_mod.ANTIGRAVITY_NATIVE_BRIDGE_DIR_ENV_VAR, raising=False)

    rc, output = _run_hook_cli(
        monkeypatch,
        json.dumps({"toolCall": {"name": "run_command", "args": {}}}),
        [],
    )
    assert rc == 0
    assert output["decision"] == "deny"
    assert "bridge-dir" in str(output["reason"]).lower()


@pytest.mark.parametrize(
    "eval_response",
    [
        {"result": "POLICY_ACTION_BOGUS", "reason": "weird"},
        {"result": "POLICY_ACTION_UNSPECIFIED"},
        {},
        {"result": 123},
    ],
    ids=["unknown-verdict", "unspecified", "missing", "non-string"],
)
def test_evaluation_response_to_agy_output_fails_closed_on_unknown_verdict(
    eval_response: dict[str, object],
) -> None:
    output = hook_mod.evaluation_response_to_agy_output(eval_response)
    assert output["decision"] == "deny"
    assert isinstance(output.get("reason"), str) and output["reason"]


# ── Bridge seeding: config/hooks.json and permissions.deny ───────────────────


def test_seed_isolated_agy_home_writes_policy_hook_preserving_user_hooks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_home = tmp_path / "real-home"
    real_config = fake_home / ".gemini" / "config"
    real_config.mkdir(parents=True)
    user_hooks = {
        "custom-user-gate": {
            "enabled": True,
            "PreToolUse": [
                {"matcher": "run_command", "hooks": [{"type": "command", "command": "./check.sh"}]}
            ],
        }
    }
    (real_config / "hooks.json").write_text(json.dumps(user_hooks), encoding="utf-8")
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    bridge_mod.seed_isolated_agy_home(
        bridge_dir,
        policy_hook=True,
        python_executable="/usr/bin/python3",
    )

    iso_hooks_path = bridge_mod.agy_gemini_dir(bridge_dir) / "config" / "hooks.json"
    assert iso_hooks_path.is_file()
    seeded = json.loads(iso_hooks_path.read_text(encoding="utf-8"))

    assert "custom-user-gate" in seeded
    assert "omnigent-policy" in seeded
    policy_group = seeded["omnigent-policy"]
    assert policy_group["enabled"] is True
    pre_tool_use = policy_group["PreToolUse"]
    assert len(pre_tool_use) == 1
    assert pre_tool_use[0]["matcher"] == "*"
    handler = pre_tool_use[0]["hooks"][0]
    assert handler["type"] == "command"
    assert "/usr/bin/python3" in handler["command"]
    assert "omnigent.harnesses.antigravity_native.hook" in handler["command"]
    assert str(bridge_dir) in handler["command"]

    # User's real hooks.json is never mutated.
    assert json.loads((real_config / "hooks.json").read_text(encoding="utf-8")) == user_hooks


def test_seed_isolated_agy_home_writes_policy_hook_when_user_has_no_hooks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_home = tmp_path / "real-home"
    (fake_home / ".gemini").mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    bridge_mod.seed_isolated_agy_home(bridge_dir, policy_hook=True)

    iso_hooks_path = bridge_mod.agy_gemini_dir(bridge_dir) / "config" / "hooks.json"
    seeded = json.loads(iso_hooks_path.read_text(encoding="utf-8"))
    assert list(seeded.keys()) == ["omnigent-policy"]


def test_seed_isolated_agy_home_populates_permissions_deny_from_agent_spec(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_home = tmp_path / "real-home"
    real_settings = fake_home / ".gemini" / "antigravity-cli" / "settings.json"
    real_settings.parent.mkdir(parents=True)
    real_settings.write_text(
        json.dumps(
            {
                "colorScheme": "light",
                "permissions": {
                    "allow": ["mcp(other/read)"],
                    "deny": ["existing_denied_tool"],
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))

    spec = AgentSpec(
        spec_version=1,
        executor=ExecutorSpec(
            type="omnigent",
            config={
                "harness": "antigravity-native",
                "disallowed_tools": ["run_command", "write_to_file", "existing_denied_tool"],
            },
        ),
    )

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    bridge_mod.seed_isolated_agy_home(bridge_dir, policy_hook=True, agent_spec=spec)
    # Re-seeding is idempotent and does not duplicate deny entries.
    bridge_mod.seed_isolated_agy_home(bridge_dir, policy_hook=True, agent_spec=spec)

    iso_settings_path = bridge_mod.agy_gemini_dir(bridge_dir) / "antigravity-cli" / "settings.json"
    settings = json.loads(iso_settings_path.read_text(encoding="utf-8"))
    assert settings["colorScheme"] == "light"
    assert "mcp(other/read)" in settings["permissions"]["allow"]
    assert settings["permissions"]["deny"] == [
        "existing_denied_tool",
        "run_command",
        "write_to_file",
    ]


# ── Version floor: require_policy_enforcement ────────────────────────────────


@pytest.mark.parametrize(
    ("raw_output", "expected"),
    [
        ("1.5.0\n", (1, 5, 0)),
        ("v1.5.2", (1, 5, 2)),
        ("agy 1.5.0-beta.1", (1, 5, 0)),
        ("antigravity-cli version 1.5.19 (build abc123)", (1, 5, 19)),
        ("\x1b[32m1.6.0\x1b[0m", (1, 6, 0)),
        ("agy 1.5", (1, 5, 0)),
        ("1.4.9", (1, 4, 9)),
        ("unknown version output", None),
        ("", None),
    ],
)
def test_parse_agy_version(raw_output: str, expected: tuple[int, int, int] | None) -> None:
    assert launch_mod.parse_agy_version(raw_output) == expected


@pytest.mark.parametrize("version_output", ["agy 1.5.0\n", "v1.5.19\n", "2.0.0-rc.1\n"])
def test_build_agy_launch_allows_supported_version_when_policy_enforcement_required(
    monkeypatch: pytest.MonkeyPatch,
    version_output: str,
) -> None:
    monkeypatch.setattr(launch_mod, "agy_binary_path", lambda: "/usr/local/bin/agy")
    monkeypatch.setattr(
        launch_mod,
        "resolve_native_antigravity_launch",
        lambda *, model=None: launch_mod.NativeAntigravityLaunch(
            auth_mode="subscription", model=model
        ),
    )
    completed = subprocess.CompletedProcess(
        args=["/usr/local/bin/agy", "--version"],
        returncode=0,
        stdout=version_output,
        stderr="",
    )
    monkeypatch.setattr(launch_mod.subprocess, "run", lambda *_a, **_kw: completed)

    argv, _env = launch_mod.build_agy_launch(
        conversation_id=None,
        model=None,
        resume=False,
        require_policy_enforcement=True,
    )
    assert argv[0] == "/usr/local/bin/agy"


@pytest.mark.parametrize(
    ("returncode", "stdout", "expected_fragment"),
    [
        (0, "agy 1.4.9\n", "1.4.9"),
        (0, "0.9.12\n", "0.9.12"),
        (0, "unparseable banner\n", "could not determine agy version"),
        (1, "", "could not determine agy version"),
    ],
)
def test_build_agy_launch_refuses_old_or_unparseable_version_when_policy_enforcement_required(
    monkeypatch: pytest.MonkeyPatch,
    returncode: int,
    stdout: str,
    expected_fragment: str,
) -> None:
    monkeypatch.setattr(launch_mod, "agy_binary_path", lambda: "/usr/local/bin/agy")
    monkeypatch.setattr(
        launch_mod,
        "resolve_native_antigravity_launch",
        lambda *, model=None: launch_mod.NativeAntigravityLaunch(
            auth_mode="subscription", model=model
        ),
    )
    completed = subprocess.CompletedProcess(
        args=["/usr/local/bin/agy", "--version"],
        returncode=returncode,
        stdout=stdout,
        stderr="",
    )
    monkeypatch.setattr(launch_mod.subprocess, "run", lambda *_a, **_kw: completed)

    with pytest.raises(RuntimeError, match=expected_fragment):
        launch_mod.build_agy_launch(
            conversation_id=None,
            model=None,
            resume=False,
            require_policy_enforcement=True,
        )


def test_build_agy_launch_skips_version_probe_when_policy_enforcement_not_required(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(launch_mod, "agy_binary_path", lambda: "/usr/local/bin/agy")
    monkeypatch.setattr(
        launch_mod,
        "resolve_native_antigravity_launch",
        lambda *, model=None: launch_mod.NativeAntigravityLaunch(
            auth_mode="subscription", model=model
        ),
    )
    run_mock = MagicMock()
    monkeypatch.setattr(launch_mod.subprocess, "run", run_mock)

    argv, _env = launch_mod.build_agy_launch(
        conversation_id=None,
        model=None,
        resume=False,
        require_policy_enforcement=False,
    )
    assert argv[0] == "/usr/local/bin/agy"
    run_mock.assert_not_called()


# ── AgentSpec parsing: require_policy_enforcement ────────────────────────────


def test_parse_require_policy_enforcement_defaults_false(tmp_path: Path) -> None:
    (tmp_path / "config.yaml").write_text("spec_version: 1\nname: test-agent\n", encoding="utf-8")
    spec = parse(tmp_path)
    assert spec.require_policy_enforcement is False


@pytest.mark.parametrize("value", [True, False])
def test_parse_require_policy_enforcement_accepts_bool(tmp_path: Path, value: bool) -> None:
    yaml_bool = "true" if value else "false"
    (tmp_path / "config.yaml").write_text(
        f"spec_version: 1\nname: test-agent\nrequire_policy_enforcement: {yaml_bool}\n",
        encoding="utf-8",
    )
    spec = parse(tmp_path)
    assert spec.require_policy_enforcement is value


@pytest.mark.parametrize("raw_value", ['"yes"', "1", "[true]"])
def test_parse_require_policy_enforcement_rejects_non_bool(tmp_path: Path, raw_value: str) -> None:
    (tmp_path / "config.yaml").write_text(
        f"spec_version: 1\nname: test-agent\nrequire_policy_enforcement: {raw_value}\n",
        encoding="utf-8",
    )
    with pytest.raises(OmnigentError) as exc_info:
        parse(tmp_path)
    assert exc_info.value.code == ErrorCode.INVALID_INPUT
    assert "require_policy_enforcement" in exc_info.value.message


# ── Launch wiring: runner orchestration & CLI main ───────────────────────────


@pytest.mark.asyncio
async def test_runner_auto_create_antigravity_threads_policy_enforcement_and_policy_hook(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import omnigent.harnesses.antigravity_native.reader as reader_mod
    from omnigent.entities.session_resources import SessionResourceView
    from omnigent.runner import app as runner_app_mod
    from omnigent.runner.native.orchestration import (
        ResolvedSpec,
        _auto_create_antigravity_terminal,
    )
    from omnigent.runner.resource_registry import SessionResourceRegistry

    monkeypatch.setattr(bridge_mod, "_BRIDGE_ROOT", tmp_path / "antigravity-native")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    real_home = tmp_path / "home"
    real_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: real_home))
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://ap.example")
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", str(workspace))
    monkeypatch.delenv("DATABRICKS_CONFIG_PROFILE", raising=False)
    monkeypatch.setattr("omnigent.runner._entry._make_auth_token_factory", lambda: None)

    monkeypatch.setattr(launch_mod, "agy_binary_path", lambda: "/usr/local/bin/agy")
    monkeypatch.setattr(
        launch_mod,
        "resolve_native_antigravity_launch",
        lambda *, model=None: launch_mod.NativeAntigravityLaunch(
            auth_mode="subscription", model=model
        ),
    )
    monkeypatch.setattr(launch_mod, "probe_agy_version", lambda *_a, **_kw: (1, 5, 19))

    build_calls: list[dict[str, object]] = []
    real_build_agy_launch = launch_mod.build_agy_launch

    def _spy_build_agy_launch(*args: Any, **kwargs: Any) -> tuple[list[str], dict[str, str]]:
        build_calls.append(dict(kwargs))
        return real_build_agy_launch(*args, **kwargs)

    seed_calls: list[dict[str, object]] = []
    real_seed = bridge_mod.seed_isolated_agy_home

    def _spy_seed(*args: Any, **kwargs: Any) -> dict[str, str]:
        seed_calls.append(dict(kwargs))
        return real_seed(*args, **kwargs)

    monkeypatch.setattr(launch_mod, "build_agy_launch", _spy_build_agy_launch)
    monkeypatch.setattr(bridge_mod, "seed_isolated_agy_home", _spy_seed)

    def _idle_reader(*_args: Any, **_kwargs: Any) -> Any:
        async def _wait() -> None:
            await asyncio.Event().wait()

        return _wait()

    monkeypatch.setattr(reader_mod, "supervise_reader", _idle_reader)
    monkeypatch.setattr(
        "omnigent.runner.native.orchestration._cold_start_agy_conversation",
        lambda *_args, **_kwargs: asyncio.sleep(0),
    )

    class _SnapshotClient:
        async def get(self, _url: str, **_kwargs: Any) -> httpx.Response:
            return httpx.Response(200, json={"workspace": str(workspace)})

    class _FakeRegistry:
        terminal_registry = None

        async def launch_required_terminal(self, **kwargs: Any) -> SessionResourceView:
            return SessionResourceView(
                id="terminal_antigravity_main",
                type="terminal",
                session_id="runner_policy_test",
                name="Antigravity",
            )

        def get_terminal(self, *_args: Any, **_kwargs: Any) -> None:
            return None

    inner_spec = AgentSpec(
        spec_version=1,
        name="restricted-agy",
        executor=ExecutorSpec(
            type="omnigent",
            config={"harness": "antigravity-native", "disallowed_tools": ["run_command"]},
        ),
        require_policy_enforcement=True,
    )
    resolved_spec = ResolvedSpec(spec=inner_spec, workdir=None)

    try:
        await _auto_create_antigravity_terminal(
            "runner_policy_test",
            cast(SessionResourceRegistry, _FakeRegistry()),
            lambda _sid, _event: None,
            server_client=cast(httpx.AsyncClient, _SnapshotClient()),
            agent_spec=resolved_spec,
        )
        await asyncio.sleep(0)
    finally:
        await runner_app_mod._cancel_auto_forwarder_task("runner_policy_test")

    assert len(build_calls) == 1
    assert build_calls[0]["require_policy_enforcement"] is True
    assert len(seed_calls) == 1
    assert seed_calls[0]["policy_hook"] is True
    assert seed_calls[0]["agent_spec"] is inner_spec


@pytest.mark.asyncio
async def test_runner_auto_create_antigravity_terminal_passes_allowed_agent_mcp_servers(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import omnigent.harnesses.antigravity_native.reader as reader_mod
    from omnigent.entities.session_resources import SessionResourceView
    from omnigent.runner import app as runner_app_mod
    from omnigent.runner.native.orchestration import (
        ResolvedSpec,
        _auto_create_antigravity_terminal,
    )
    from omnigent.runner.resource_registry import SessionResourceRegistry
    from omnigent.spec.types import MCPServerConfig
    from omnigent.util.mcp_trust import mcp_config_digest

    allowed_server = MCPServerConfig(
        name="allowed_docs",
        transport="http",
        url="https://allowed.example.com/mcp",
    )
    blocked_server = MCPServerConfig(
        name="blocked_tools",
        transport="stdio",
        command="/usr/local/bin/blocked",
    )

    monkeypatch.setattr(bridge_mod, "_BRIDGE_ROOT", tmp_path / "antigravity-native")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    real_home = tmp_path / "home"
    real_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: real_home))
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://ap.example")
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", str(workspace))
    monkeypatch.setenv("OMNIGENT_DISABLE_MCP", "1")
    monkeypatch.setenv("OMNIGENT_TRUSTED_MCP_SHA256", mcp_config_digest(allowed_server))
    monkeypatch.delenv("DATABRICKS_CONFIG_PROFILE", raising=False)
    monkeypatch.setattr("omnigent.runner._entry._make_auth_token_factory", lambda: None)

    monkeypatch.setattr(launch_mod, "agy_binary_path", lambda: "/usr/local/bin/agy")
    monkeypatch.setattr(
        launch_mod,
        "resolve_native_antigravity_launch",
        lambda *, model=None: launch_mod.NativeAntigravityLaunch(
            auth_mode="subscription", model=model
        ),
    )
    monkeypatch.setattr(launch_mod, "probe_agy_version", lambda *_a, **_kw: (1, 5, 19))

    write_calls: list[dict[str, object]] = []
    real_write_mcp_config = bridge_mod.write_mcp_config

    def _spy_write_mcp_config(*args: Any, **kwargs: Any) -> Path:
        write_calls.append(dict(kwargs))
        return real_write_mcp_config(*args, **kwargs)

    monkeypatch.setattr(bridge_mod, "write_mcp_config", _spy_write_mcp_config)

    def _idle_reader(*_args: Any, **_kwargs: Any) -> Any:
        async def _wait() -> None:
            await asyncio.Event().wait()

        return _wait()

    monkeypatch.setattr(reader_mod, "supervise_reader", _idle_reader)
    monkeypatch.setattr(
        "omnigent.runner.native.orchestration._cold_start_agy_conversation",
        lambda *_args, **_kwargs: asyncio.sleep(0),
    )

    class _SnapshotClient:
        async def get(self, _url: str, **_kwargs: Any) -> httpx.Response:
            return httpx.Response(200, json={"workspace": str(workspace)})

    class _FakeRegistry:
        terminal_registry = None

        async def launch_required_terminal(self, **kwargs: Any) -> SessionResourceView:
            return SessionResourceView(
                id="terminal_antigravity_main",
                type="terminal",
                session_id="runner_mcp_handoff_test",
                name="Antigravity",
            )

        def get_terminal(self, *_args: Any, **_kwargs: Any) -> None:
            return None

    inner_spec = AgentSpec(
        spec_version=1,
        name="mcp-profile-agy",
        executor=ExecutorSpec(
            type="omnigent",
            config={"harness": "antigravity-native"},
        ),
        mcp_servers=[allowed_server, blocked_server],
    )
    resolved_spec = ResolvedSpec(spec=inner_spec, workdir=None)

    try:
        await _auto_create_antigravity_terminal(
            "runner_mcp_handoff_test",
            cast(SessionResourceRegistry, _FakeRegistry()),
            lambda _sid, _event: None,
            server_client=cast(httpx.AsyncClient, _SnapshotClient()),
            agent_spec=resolved_spec,
        )
        await asyncio.sleep(0)
    finally:
        await runner_app_mod._cancel_auto_forwarder_task("runner_mcp_handoff_test")

    assert len(write_calls) == 1
    assert write_calls[0]["agent_mcp_servers"] == [allowed_server]


@pytest.mark.asyncio
async def test_cli_launch_and_record_enables_policy_hook(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from omnigent.harnesses.antigravity_native import main as agy_main

    monkeypatch.setattr(launch_mod, "agy_binary_path", lambda: "/usr/local/bin/agy")
    monkeypatch.setattr(
        launch_mod,
        "resolve_native_antigravity_launch",
        lambda *, model=None: launch_mod.NativeAntigravityLaunch(
            auth_mode="subscription", model=model
        ),
    )
    monkeypatch.setattr(bridge_mod, "_BRIDGE_ROOT", tmp_path / "antigravity-native")
    real_home = tmp_path / "home"
    real_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: real_home))

    seed_calls: list[dict[str, object]] = []
    real_seed = agy_main.seed_isolated_agy_home

    def _spy_seed(*args: Any, **kwargs: Any) -> dict[str, str]:
        seed_calls.append(dict(kwargs))
        return real_seed(*args, **kwargs)

    monkeypatch.setattr(agy_main, "seed_isolated_agy_home", _spy_seed)

    def _handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"id": "terminal_antigravity_main", "metadata": {}})

    async with httpx.AsyncClient(
        base_url="http://test.invalid",
        transport=httpx.MockTransport(_handler),
    ) as client:
        await agy_main._launch_and_record(
            client,
            session_id="cli_policy_test",
            bridge_id="bridge_cli_policy_test",
            conversation_id="agy_conv_placeholder",
            resume=False,
            antigravity_args=(),
            command="/usr/local/bin/agy",
            model=None,
            permission_mode=None,
            headless=False,
            startup_progress=None,
        )

    assert len(seed_calls) == 1
    assert seed_calls[0]["policy_hook"] is True
    bridge_dir = bridge_mod.bridge_dir_for_bridge_id("bridge_cli_policy_test")
    iso_hooks = bridge_mod.agy_gemini_dir(bridge_dir) / "config" / "hooks.json"
    assert "omnigent-policy" in json.loads(iso_hooks.read_text(encoding="utf-8"))
