"""Unit tests for native antigravity-native AGY_CLI_AUTO_COMPACT_OVERRIDE propagation."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import httpx
import pytest

from omnigent.autocompact import (
    AGY_AUTOCOMPACT_ENV_VAR,
    AUTOCOMPACT_TOKENS_ENV_VAR,
    RUNNER_AUTOCOMPACT_TOKENS_ENV_VAR,
    agy_autocompact_env_override,
    clear_session_autocompact_tokens,
    set_session_autocompact_tokens,
)
from omnigent.harnesses.antigravity_native import bridge as agy_bridge
from omnigent.harnesses.antigravity_native import launch as agy_launch
from omnigent.harnesses.antigravity_native import main as agy_main
from omnigent.harnesses.antigravity_native.launch import (
    NativeAntigravityLaunch,
    build_agy_launch,
)
from omnigent.spec.types import AgentSpec, CompactionConfig, ExecutorSpec


@pytest.fixture(autouse=True)
def _reset_autocompact_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    clear_session_autocompact_tokens()
    for var in (
        AGY_AUTOCOMPACT_ENV_VAR,
        AUTOCOMPACT_TOKENS_ENV_VAR,
        RUNNER_AUTOCOMPACT_TOKENS_ENV_VAR,
    ):
        monkeypatch.delenv(var, raising=False)
    yield
    clear_session_autocompact_tokens()


def _stub_agy_launch_prereqs(
    monkeypatch: pytest.MonkeyPatch,
    *,
    extra_env: dict[str, str] | None = None,
) -> None:
    monkeypatch.setattr(agy_launch, "agy_binary_path", lambda: "/usr/local/bin/agy")
    monkeypatch.setattr(
        agy_launch,
        "resolve_native_antigravity_launch",
        lambda *, model=None: NativeAntigravityLaunch(
            auth_mode="subscription",
            model=model,
            extra_env=dict(extra_env or {}),
        ),
    )


# ---------------------------------------------------------------------------
# agy_autocompact_env_override helper
# ---------------------------------------------------------------------------


def test_agy_autocompact_env_override_sets_cap_and_ignores_unset_or_invalid() -> None:
    assert agy_autocompact_env_override(autocompact_tokens=250_000, ambient_env={}) == {
        AGY_AUTOCOMPACT_ENV_VAR: "250000"
    }
    assert agy_autocompact_env_override(autocompact_tokens=None, ambient_env={}) == {}
    assert agy_autocompact_env_override(autocompact_tokens=0, ambient_env={}) == {}
    assert agy_autocompact_env_override(autocompact_tokens=-500, ambient_env={}) == {}
    assert agy_autocompact_env_override(autocompact_tokens=True, ambient_env={}) == {}


@pytest.mark.parametrize("explicit_value", ["400000", "200K", "80%"])
def test_agy_autocompact_env_override_respects_explicit_env_overrides(
    explicit_value: str,
) -> None:
    assert (
        agy_autocompact_env_override(
            autocompact_tokens=250_000,
            target_env={AGY_AUTOCOMPACT_ENV_VAR: explicit_value},
            ambient_env={},
        )
        == {}
    )
    assert (
        agy_autocompact_env_override(
            autocompact_tokens=250_000,
            target_env={},
            ambient_env={AGY_AUTOCOMPACT_ENV_VAR: explicit_value},
        )
        == {}
    )
    # Whitespace-only values are treated as unset.
    assert agy_autocompact_env_override(
        autocompact_tokens=250_000,
        target_env={AGY_AUTOCOMPACT_ENV_VAR: "   "},
        ambient_env={AGY_AUTOCOMPACT_ENV_VAR: " "},
    ) == {AGY_AUTOCOMPACT_ENV_VAR: "250000"}


# ---------------------------------------------------------------------------
# build_agy_launch integration
# ---------------------------------------------------------------------------


def test_build_agy_launch_sets_and_respects_autocompact_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_agy_launch_prereqs(monkeypatch)

    # Unset leaves AGY_CLI_AUTO_COMPACT_OVERRIDE absent (agy keeps its default).
    _, env_unset = build_agy_launch(conversation_id=None, model=None, resume=False)
    assert AGY_AUTOCOMPACT_ENV_VAR not in env_unset

    # Positive token cap injects AGY_CLI_AUTO_COMPACT_OVERRIDE.
    _, env_set = build_agy_launch(
        conversation_id=None,
        model=None,
        resume=False,
        autocompact_tokens=250_000,
    )
    assert env_set[AGY_AUTOCOMPACT_ENV_VAR] == "250000"

    # Explicit ambient env override wins over central cap.
    monkeypatch.setenv(AGY_AUTOCOMPACT_ENV_VAR, "80%")
    _, env_ambient = build_agy_launch(
        conversation_id=None,
        model=None,
        resume=False,
        autocompact_tokens=250_000,
    )
    assert AGY_AUTOCOMPACT_ENV_VAR not in env_ambient

    # Explicit launch extra_env override also wins.
    monkeypatch.delenv(AGY_AUTOCOMPACT_ENV_VAR, raising=False)
    _stub_agy_launch_prereqs(monkeypatch, extra_env={AGY_AUTOCOMPACT_ENV_VAR: "180K"})
    _, env_extra = build_agy_launch(
        conversation_id=None,
        model=None,
        resume=False,
        autocompact_tokens=250_000,
    )
    assert env_extra[AGY_AUTOCOMPACT_ENV_VAR] == "180K"


# ---------------------------------------------------------------------------
# CLI launch path (_launch_and_record)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cli_launch_and_record_propagates_autocompact_tokens_and_respects_override(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _stub_agy_launch_prereqs(monkeypatch)
    monkeypatch.setattr(agy_bridge, "_BRIDGE_ROOT", tmp_path / "antigravity-native")
    real_home = tmp_path / "home"
    real_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: real_home))

    captured_envs: list[dict[str, str]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        captured_envs.append(dict(body["spec"]["env"]))
        return httpx.Response(200, json={"id": "terminal_antigravity_main", "metadata": {}})

    transport = httpx.MockTransport(_handler)

    async def _run_once(session_id: str) -> dict[str, str]:
        async with httpx.AsyncClient(
            base_url="http://test.invalid", transport=transport
        ) as client:
            await agy_main._launch_and_record(
                client,
                session_id=session_id,
                bridge_id=f"bridge_{session_id}",
                conversation_id="agy_conv_placeholder",
                resume=False,
                antigravity_args=(),
                command="/usr/local/bin/agy",
                model=None,
                permission_mode=None,
                headless=False,
                startup_progress=None,
            )
        return captured_envs[-1]

    # Unset -> no override injected.
    env_unset = await _run_once("sess_unset")
    assert AGY_AUTOCOMPACT_ENV_VAR not in env_unset

    # Ambient env -> propagated.
    monkeypatch.setenv(AUTOCOMPACT_TOKENS_ENV_VAR, "240000")
    env_ambient = await _run_once("sess_ambient")
    assert env_ambient[AGY_AUTOCOMPACT_ENV_VAR] == "240000"

    # Runner env beats ambient env.
    monkeypatch.setenv(RUNNER_AUTOCOMPACT_TOKENS_ENV_VAR, "220000")
    env_runner = await _run_once("sess_runner")
    assert env_runner[AGY_AUTOCOMPACT_ENV_VAR] == "220000"

    # Session-init cap beats runner env.
    set_session_autocompact_tokens("sess_init", 200_000)
    env_session = await _run_once("sess_init")
    assert env_session[AGY_AUTOCOMPACT_ENV_VAR] == "200000"

    # Explicit AGY_CLI_AUTO_COMPACT_OVERRIDE wins over everything.
    monkeypatch.setenv(AGY_AUTOCOMPACT_ENV_VAR, "75%")
    env_explicit = await _run_once("sess_init")
    assert AGY_AUTOCOMPACT_ENV_VAR not in env_explicit


# ---------------------------------------------------------------------------
# Runner launch path (_auto_create_antigravity_terminal)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_runner_auto_create_antigravity_sets_and_respects_autocompact_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import omnigent.harnesses.antigravity_native.reader as reader_mod
    from omnigent.entities.session_resources import SessionResourceView
    from omnigent.runner import app as runner_app_mod
    from omnigent.runner.native.orchestration import _auto_create_antigravity_terminal
    from omnigent.runner.resource_registry import SessionResourceRegistry

    _stub_agy_launch_prereqs(monkeypatch)
    monkeypatch.setattr(agy_bridge, "_BRIDGE_ROOT", tmp_path / "antigravity-native")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    real_home = tmp_path / "home"
    real_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: real_home))
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://ap.example")
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", str(workspace))
    monkeypatch.delenv("DATABRICKS_CONFIG_PROFILE", raising=False)
    monkeypatch.setattr("omnigent.runner._entry._make_auth_token_factory", lambda: None)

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

    async def _run_auto_create(
        session_id: str,
        *,
        agent_spec: AgentSpec | None = None,
    ) -> dict[str, str]:
        captured: dict[str, str] = {}

        class _FakeRegistry:
            terminal_registry = None

            async def launch_required_terminal(self, **kwargs: Any) -> SessionResourceView:
                spec = kwargs["spec"]
                captured.update(spec.env)
                return SessionResourceView(
                    id="terminal_antigravity_main",
                    type="terminal",
                    session_id=session_id,
                    name="Antigravity",
                )

            def get_terminal(self, *_args: Any, **_kwargs: Any) -> None:
                return None

        try:
            await _auto_create_antigravity_terminal(
                session_id,
                cast(SessionResourceRegistry, _FakeRegistry()),
                lambda _sid, _event: None,
                server_client=cast(httpx.AsyncClient, _SnapshotClient()),
                agent_spec=agent_spec,
            )
            await asyncio.sleep(0)
        finally:
            await runner_app_mod._cancel_auto_forwarder_task(session_id)
        return captured

    # Unset -> no override injected.
    assert AGY_AUTOCOMPACT_ENV_VAR not in await _run_auto_create("runner_unset")

    # Runner env propagated into launched terminal env.
    monkeypatch.setenv(RUNNER_AUTOCOMPACT_TOKENS_ENV_VAR, "260000")
    assert (await _run_auto_create("runner_env"))[AGY_AUTOCOMPACT_ENV_VAR] == "260000"

    # Session-init overrides runner env.
    set_session_autocompact_tokens("runner_sess", 210_000)
    assert (await _run_auto_create("runner_sess"))[AGY_AUTOCOMPACT_ENV_VAR] == "210000"

    # AgentSpec compaction.autocompact_tokens overrides session-init.
    spec = AgentSpec(
        spec_version=1,
        name="agy-agent",
        executor=ExecutorSpec(type="omnigent", config={"harness": "antigravity-native"}),
        compaction=CompactionConfig(autocompact_tokens=175_000),
    )
    assert (await _run_auto_create("runner_sess", agent_spec=spec))[
        AGY_AUTOCOMPACT_ENV_VAR
    ] == "175000"

    # Explicit AGY_CLI_AUTO_COMPACT_OVERRIDE in env wins over agent spec & server config.
    monkeypatch.setenv(AGY_AUTOCOMPACT_ENV_VAR, "350K")
    assert AGY_AUTOCOMPACT_ENV_VAR not in await _run_auto_create("runner_sess", agent_spec=spec)
