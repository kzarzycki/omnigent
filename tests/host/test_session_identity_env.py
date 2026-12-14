"""Per-session identity env (``OMNIGENT_SESSION_ID`` / ``OMNIGENT_SESSION_URL``)."""

from __future__ import annotations

import asyncio
from pathlib import Path

import click
import pytest

from omnigent.debug_logging import (
    PRIMARY_SESSION_ID_ENV_VAR,
    SESSION_ID_ENV_VAR,
    SESSION_URL_ENV_VAR,
    build_session_identity_env,
    current_session_id_scope,
)
from omnigent.host.session_env import is_forwardable_name, requested_session_env
from omnigent.inner.agent_env import clean_agent_env
from omnigent.runner.native import orchestration

SERVER = "https://omnigent.example.com"
PRIMARY = "a" * 32
CHILD = "b" * 32


def test_builds_id_and_canonical_url() -> None:
    assert build_session_identity_env(CHILD, SERVER) == {
        SESSION_ID_ENV_VAR: CHILD,
        SESSION_URL_ENV_VAR: f"{SERVER}/c/{CHILD}",
    }


def test_strips_trailing_slashes_from_server_url() -> None:
    env = build_session_identity_env(CHILD, SERVER + "//")
    assert env[SESSION_URL_ENV_VAR] == f"{SERVER}/c/{CHILD}"


@pytest.mark.parametrize("server_url", [None, "", "  "])
def test_without_server_url_only_the_id_is_set(server_url: str | None) -> None:
    assert build_session_identity_env(CHILD, server_url) == {SESSION_ID_ENV_VAR: CHILD}


def test_without_session_id_nothing_is_set() -> None:
    assert build_session_identity_env(None, SERVER) == {}


def test_agent_env_admits_identity_variables_from_the_source() -> None:
    source = {
        "PATH": "/usr/bin",
        SESSION_ID_ENV_VAR: CHILD,
        SESSION_URL_ENV_VAR: f"{SERVER}/c/{CHILD}",
        "AWS_SECRET_ACCESS_KEY": "nope",  # pragma: allowlist secret
    }
    env = clean_agent_env(source=source)
    assert env[SESSION_ID_ENV_VAR] == CHILD
    assert env[SESSION_URL_ENV_VAR] == f"{SERVER}/c/{CHILD}"
    assert "AWS_SECRET_ACCESS_KEY" not in env


def test_sdk_child_session_gets_its_own_identity_not_the_primary() -> None:
    """A child co-located in the primary's runner is told apart by the request scope."""
    source = {
        "PATH": "/usr/bin",
        "RUNNER_SERVER_URL": SERVER + "/",
        PRIMARY_SESSION_ID_ENV_VAR: PRIMARY,
        SESSION_ID_ENV_VAR: PRIMARY,
        SESSION_URL_ENV_VAR: f"{SERVER}/c/{PRIMARY}",
    }
    with current_session_id_scope(CHILD):
        env = clean_agent_env(source=source)
    assert env[SESSION_ID_ENV_VAR] == CHILD
    assert env[SESSION_URL_ENV_VAR] == f"{SERVER}/c/{CHILD}"
    # The primary-session variable is not rewritten by the identity stamp.
    assert source[PRIMARY_SESSION_ID_ENV_VAR] == PRIMARY


def test_sdk_env_without_bound_session_keeps_ambient_values() -> None:
    source = {"PATH": "/usr/bin", SESSION_ID_ENV_VAR: PRIMARY}
    assert clean_agent_env(source=source)[SESSION_ID_ENV_VAR] == PRIMARY


def test_native_spawn_env_names_the_session_itself(monkeypatch: pytest.MonkeyPatch) -> None:
    """Native launch seam: the child's own id and URL, beside the harness's own vars."""
    monkeypatch.setenv("RUNNER_SERVER_URL", SERVER + "/")
    monkeypatch.setenv(PRIMARY_SESSION_ID_ENV_VAR, PRIMARY)

    async def fake_base(*_a: object, **_k: object) -> dict[str, str]:
        return {"HARNESS_X_BRIDGE_DIR": "/tmp/bridge"}

    monkeypatch.setattr(orchestration, "_resolve_native_spawn_env_base", fake_base)
    env = asyncio.run(
        orchestration._resolve_native_spawn_env(
            "claude-native",
            CHILD,
            server_client=None,
            optional_labels={},  # type: ignore[arg-type]
        )
    )
    assert env == {
        "HARNESS_X_BRIDGE_DIR": "/tmp/bridge",
        SESSION_ID_ENV_VAR: CHILD,
        SESSION_URL_ENV_VAR: f"{SERVER}/c/{CHILD}",
    }
    assert PRIMARY_SESSION_ID_ENV_VAR not in env


def test_non_native_harness_gets_no_spawn_env(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_base(*_a: object, **_k: object) -> None:
        return None

    monkeypatch.setattr(orchestration, "_resolve_native_spawn_env_base", fake_base)
    assert (
        asyncio.run(
            orchestration._resolve_native_spawn_env(
                "claude-sdk",
                CHILD,
                server_client=None,
                optional_labels={},  # type: ignore[arg-type]
            )
        )
        is None
    )


@pytest.mark.parametrize("bridge", ["devin_native", "kiro_native"])
def test_allowlisted_terminal_envs_carry_identity(
    bridge: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import importlib

    module = importlib.import_module(f"omnigent.harnesses.{bridge}.bridge")
    monkeypatch.setattr(module, "prepare_bridge_dir", lambda _sid: tmp_path)
    builder = getattr(module, f"build_{bridge}_terminal_env")
    env = builder(CHILD, source_env={"PATH": "/usr/bin", "RUNNER_SERVER_URL": SERVER + "/"})
    assert env[SESSION_ID_ENV_VAR] == CHILD
    assert env[SESSION_URL_ENV_VAR] == f"{SERVER}/c/{CHILD}"


def test_opencode_server_env_keeps_identity(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from omnigent.harnesses.opencode_native.app_server import filtered_server_env

    monkeypatch.setenv(SESSION_ID_ENV_VAR, CHILD)
    monkeypatch.setenv(SESSION_URL_ENV_VAR, f"{SERVER}/c/{CHILD}")
    env = filtered_server_env(bridge_dir=tmp_path, auth_secret="s")
    assert env[SESSION_ID_ENV_VAR] == CHILD
    assert env[SESSION_URL_ENV_VAR] == f"{SERVER}/c/{CHILD}"


def test_cloud_session_creation_forwards_identity_env_via_flag_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """claude-cloud forwards OMNIGENT_SESSION_ID/URL into the VM via apply_flag_settings.env."""
    import importlib.util

    path = (
        Path(__file__).resolve().parents[2] / "integrations/claude-cloud-acp/claude_cloud_acp.py"
    )
    spec = importlib.util.spec_from_file_location("_claude_cloud_acp_test", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    src = {"remote_url": "https://github.com/org/repo.git", "ref": "main"}

    # Absent from env -> settings stays unchanged (no empty "env" key).
    monkeypatch.delenv(SESSION_ID_ENV_VAR, raising=False)
    monkeypatch.delenv(SESSION_URL_ENV_VAR, raising=False)
    body_without = mod.creation_body("hi", src, None, None)
    flag_without = [
        ev["payload"]["request"]["settings"]
        for ev in body_without["events"]
        if ev["payload"].get("request", {}).get("subtype") == "apply_flag_settings"
    ]
    assert len(flag_without) == 1
    assert "env" not in flag_without[0]

    # Present in env -> forwarded into settings["env"] for the cloud VM's shell.
    monkeypatch.setenv(SESSION_ID_ENV_VAR, CHILD)
    monkeypatch.setenv(SESSION_URL_ENV_VAR, f"{SERVER}/c/{CHILD}")
    body_with = mod.creation_body("hi", src, None, None)
    flag_with = [
        ev["payload"]["request"]["settings"]
        for ev in body_with["events"]
        if ev["payload"].get("request", {}).get("subtype") == "apply_flag_settings"
    ]
    assert len(flag_with) == 1
    assert flag_with[0]["env"] == {
        SESSION_ID_ENV_VAR: CHILD,
        SESSION_URL_ENV_VAR: f"{SERVER}/c/{CHILD}",
    }


@pytest.mark.parametrize("name", [SESSION_ID_ENV_VAR, SESSION_URL_ENV_VAR])
def test_user_cannot_forward_identity_names(name: str) -> None:
    assert not is_forwardable_name(name)
    with pytest.raises(click.ClickException):
        requested_session_env({"OMNIGENT_SESSION_ENV_PASSTHROUGH": name, name: "spoofed"})
