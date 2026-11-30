"""Unit tests for central autocompact_tokens config, propagation, and Claude/Codex enforcement."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import httpx
import pytest

from omnigent.autocompact import (
    AUTOCOMPACT_TOKENS_ENV_VAR,
    CLAUDE_AUTOCOMPACT_WINDOW_ENV_VAR,
    CODEX_AUTOCOMPACT_TOKEN_LIMIT_KEY,
    RUNNER_AUTOCOMPACT_TOKENS_ENV_VAR,
    claude_autocompact_env_override,
    clear_session_autocompact_tokens,
    parse_autocompact_tokens,
    resolve_effective_autocompact_tokens,
    set_session_autocompact_tokens,
)
from omnigent.entities import Conversation
from omnigent.harnesses.claude_native.main import build_native_claude_terminal_env
from omnigent.harnesses.codex_native.app_server import (
    build_codex_native_server,
    codex_autocompact_overrides,
)
from omnigent.host.connect import _build_runner_env
from omnigent.host.frames import (
    HostLaunchRunnerFrame,
    decode_host_frame,
    encode_host_frame,
)
from omnigent.inner import claude_sdk_harness
from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor
from omnigent.inner.executor import ExecutorConfig
from omnigent.runner import create_runner_app
from omnigent.runner.identity import runner_autocompact_tokens
from omnigent.runtime.agent_cache import AgentCache
from omnigent.runtime.workflow import _build_claude_sdk_spawn_env
from omnigent.server.app import create_app
from omnigent.server.runner_session_init import (
    RunnerSessionInitializer,
    post_runner_session_init,
)
from omnigent.server.server_config import load_autocompact_tokens, load_role_autocompact_tokens
from omnigent.spec.parser import _parse_compaction
from omnigent.spec.types import AgentSpec, CompactionConfig, ExecutorSpec
from omnigent.spec.validator import validate
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from tests.runner.conftest import _FakeProcessManager, _runner_client, _ScriptedHarnessClient
from tests.runner.helpers import NullServerClient


@pytest.fixture(autouse=True)
def _reset_session_autocompact_state() -> Iterator[None]:
    clear_session_autocompact_tokens()
    yield
    clear_session_autocompact_tokens()


def _make_server_app(tmp_path: Path, server_config: dict[str, object]):
    db_uri = f"sqlite:///{tmp_path / 'test.db'}"
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    return create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        server_config=server_config,
    )


# ---------------------------------------------------------------------------
# Config parsing, validation, and precedence
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, None),
        ("", None),
        ("   ", None),
        (250_000, 250_000),
        ("250000", 250_000),
        (" 180_000 ", 180_000),
    ],
)
def test_parse_autocompact_tokens_valid_and_unset(raw: object, expected: int | None) -> None:
    assert parse_autocompact_tokens(raw, source="test") == expected


@pytest.mark.parametrize(
    "raw",
    [0, -100, True, False, "0", "-50", "abc", "12.5", 12.5, [], {}],
)
def test_parse_autocompact_tokens_rejects_invalid_values(
    raw: object, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING):
        assert parse_autocompact_tokens(raw, source="test_source") is None
    assert "test_source" in caplog.text


def test_load_autocompact_tokens_env_and_yaml_precedence() -> None:
    # Unset everywhere -> None (never hardcoded).
    assert load_autocompact_tokens(config={}, environ={}) is None
    # YAML only.
    assert load_autocompact_tokens(config={"autocompact_tokens": 240_000}, environ={}) == 240_000
    # Env overrides YAML.
    assert (
        load_autocompact_tokens(
            config={"autocompact_tokens": 240_000},
            environ={AUTOCOMPACT_TOKENS_ENV_VAR: "180000"},
        )
        == 180_000
    )
    # Blank env falls back to YAML.
    assert (
        load_autocompact_tokens(
            config={"autocompact_tokens": 240_000},
            environ={AUTOCOMPACT_TOKENS_ENV_VAR: "  "},
        )
        == 240_000
    )
    # Invalid env degrades to None rather than silently applying YAML.
    assert (
        load_autocompact_tokens(
            config={"autocompact_tokens": 240_000},
            environ={AUTOCOMPACT_TOKENS_ENV_VAR: "not-an-int"},
        )
        is None
    )


def test_spec_compaction_autocompact_tokens_parse_and_validate() -> None:
    parsed = _parse_compaction({"autocompact_tokens": 220_000})
    assert parsed is not None
    assert parsed.autocompact_tokens == 220_000
    assert parsed.is_autocompact_tokens_only()

    for executor_type in ("claude_sdk", "omnigent"):
        valid_spec = AgentSpec(
            spec_version=1,
            name="demo",
            executor=ExecutorSpec(type=executor_type),
            compaction=parsed,
        )
        assert validate(valid_spec).valid

    bad_spec = AgentSpec(
        spec_version=1,
        name="demo",
        executor=ExecutorSpec(type="claude_sdk"),
        compaction=CompactionConfig(autocompact_tokens=0),
    )
    result = validate(bad_spec)
    assert not result.valid
    assert any(err.path == "compaction.autocompact_tokens" for err in result.errors)

    # Custom omnigent-managed compaction fields remain rejected on harness executors.
    disallowed = AgentSpec(
        spec_version=1,
        name="demo",
        executor=ExecutorSpec(type="claude_sdk"),
        compaction=_parse_compaction({"trigger_threshold": 0.75, "autocompact_tokens": 220_000}),
    )
    disallowed_result = validate(disallowed)
    assert not disallowed_result.valid
    assert any(err.path == "compaction" for err in disallowed_result.errors)


def test_resolve_effective_autocompact_tokens_precedence() -> None:
    spec = AgentSpec(
        spec_version=1,
        name="demo",
        executor=ExecutorSpec(type="claude_sdk"),
        compaction=CompactionConfig(autocompact_tokens=150_000),
    )
    set_session_autocompact_tokens("sess_1", 200_000)
    env = {
        RUNNER_AUTOCOMPACT_TOKENS_ENV_VAR: "250000",
        AUTOCOMPACT_TOKENS_ENV_VAR: "275000",
    }

    assert (
        resolve_effective_autocompact_tokens(
            session_id="sess_1", agent_spec=spec, explicit=120_000, env=env
        )
        == 120_000
    )
    assert resolve_effective_autocompact_tokens(session_id="sess_1", agent_spec=spec, env=env) == (
        150_000
    )
    assert resolve_effective_autocompact_tokens(session_id="sess_1", env=env) == 200_000
    assert resolve_effective_autocompact_tokens(session_id="sess_other", env=env) == 250_000
    assert (
        resolve_effective_autocompact_tokens(
            session_id="sess_other", env={AUTOCOMPACT_TOKENS_ENV_VAR: "275000"}
        )
        == 275_000
    )
    assert resolve_effective_autocompact_tokens(session_id="sess_other", env={}) is None


# ---------------------------------------------------------------------------
# Server /v1/info, HostLaunchRunnerFrame, host runner env, and session-init
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_server_info_exposes_autocompact_tokens_and_wires_host_registry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(AUTOCOMPACT_TOKENS_ENV_VAR, raising=False)

    app_unset = _make_server_app(tmp_path / "unset", server_config={})
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_unset), base_url="http://testserver"
    ) as client:
        resp = await client.get("/v1/info")
    assert resp.status_code == 200
    assert resp.json()["autocompact_tokens"] is None
    assert app_unset.state.host_registry.autocompact_tokens is None

    app_set = _make_server_app(tmp_path / "set", server_config={"autocompact_tokens": 250_000})
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_set), base_url="http://testserver"
    ) as client:
        resp = await client.get("/v1/info")
    assert resp.status_code == 200
    assert resp.json()["autocompact_tokens"] == 250_000
    assert app_set.state.host_registry.autocompact_tokens == 250_000


def test_host_launch_runner_frame_roundtrip_and_validation() -> None:
    frame = HostLaunchRunnerFrame(
        request_id="req_1",
        binding_token="tok_1",
        workspace="/tmp/ws",
        session_id="conv_1",
        autocompact_tokens=260_000,
    )
    decoded = decode_host_frame(encode_host_frame(frame))
    assert isinstance(decoded, HostLaunchRunnerFrame)
    assert decoded.autocompact_tokens == 260_000

    # Absent on older servers decodes to None.
    legacy = HostLaunchRunnerFrame(request_id="req_2", binding_token="tok_2", workspace="/tmp/ws")
    encoded_legacy = encode_host_frame(legacy)
    assert "autocompact_tokens" not in encoded_legacy
    decoded_legacy = decode_host_frame(encoded_legacy)
    assert isinstance(decoded_legacy, HostLaunchRunnerFrame)
    assert decoded_legacy.autocompact_tokens is None

    with pytest.raises(ValueError, match="autocompact_tokens"):
        decode_host_frame(
            '{"kind": "host.launch_runner", "request_id": "r", "binding_token": "t", '
            '"workspace": "/tmp", "autocompact_tokens": 0}'
        )
    with pytest.raises(ValueError, match="autocompact_tokens"):
        decode_host_frame(
            '{"kind": "host.launch_runner", "request_id": "r", "binding_token": "t", '
            '"workspace": "/tmp", "autocompact_tokens": true}'
        )


def test_build_runner_env_stamps_and_clears_autocompact_tokens() -> None:
    env_set = _build_runner_env(
        {},
        server_url="http://127.0.0.1:6767",
        runner_id="runner_1",
        binding_token="tok_1",
        workspace="/tmp/ws",
        parent_pid=1234,
        autocompact_tokens=240_000,
    )
    assert env_set[RUNNER_AUTOCOMPACT_TOKENS_ENV_VAR] == "240000"
    assert runner_autocompact_tokens(env_set) == 240_000

    env_unset = _build_runner_env(
        {RUNNER_AUTOCOMPACT_TOKENS_ENV_VAR: "999999"},
        server_url="http://127.0.0.1:6767",
        runner_id="runner_2",
        binding_token="tok_2",
        workspace="/tmp/ws",
        parent_pid=1234,
        autocompact_tokens=None,
    )
    assert RUNNER_AUTOCOMPACT_TOKENS_ENV_VAR not in env_unset
    assert runner_autocompact_tokens(env_unset) is None


@pytest.mark.asyncio
async def test_session_init_propagates_autocompact_tokens_to_runner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(AUTOCOMPACT_TOKENS_ENV_VAR, raising=False)
    monkeypatch.delenv(RUNNER_AUTOCOMPACT_TOKENS_ENV_VAR, raising=False)

    class _NoTunnels:
        def get(self, _runner_id: str) -> None:
            return None

    store = SimpleNamespace(
        get_session_owner=lambda _sid: None,
        set_labels=lambda _sid, _labels: None,
    )
    app = create_runner_app(
        process_manager=_FakeProcessManager(_ScriptedHarnessClient([])),  # type: ignore[arg-type]
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    initializer = RunnerSessionInitializer(
        _NoTunnels(),  # type: ignore[arg-type]
        server_version="0.6.0",
        conversation_store=store,  # type: ignore[arg-type]
        autocompact_tokens=210_000,
    )
    conv = Conversation(
        id="conv_child",
        created_at=1,
        updated_at=1,
        agent_id="agent_demo",
        runner_id="runner_parent",
        root_conversation_id="conv_parent",
        parent_conversation_id="conv_parent",
    )
    async with _runner_client(app) as client:
        response = await initializer.initialize(conv, client, timeout=10)
        assert response.status_code == 201, response.text

    assert resolve_effective_autocompact_tokens(session_id="conv_child", env={}) == 210_000


# ---------------------------------------------------------------------------
# Claude (claude-native + claude-sdk) enforcement
# ---------------------------------------------------------------------------


def test_claude_native_terminal_env_enforces_and_respects_override(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv(CLAUDE_AUTOCOMPACT_WINDOW_ENV_VAR, raising=False)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))

    env_unset = build_native_claude_terminal_env(None, autocompact_tokens=None)
    assert CLAUDE_AUTOCOMPACT_WINDOW_ENV_VAR not in env_unset

    env_set = build_native_claude_terminal_env(None, autocompact_tokens=250_000)
    assert env_set[CLAUDE_AUTOCOMPACT_WINDOW_ENV_VAR] == "250000"

    env_flag = build_native_claude_terminal_env(
        None, autocompact_tokens=250_000, launch_args=("--autocompact", "150k")
    )
    assert CLAUDE_AUTOCOMPACT_WINDOW_ENV_VAR not in env_flag

    (tmp_path / "settings.json").write_text('{"autoCompactWindow": 150000}')
    env_settings = build_native_claude_terminal_env(None, autocompact_tokens=250_000)
    assert CLAUDE_AUTOCOMPACT_WINDOW_ENV_VAR not in env_settings
    (tmp_path / "settings.json").unlink()

    monkeypatch.setenv(CLAUDE_AUTOCOMPACT_WINDOW_ENV_VAR, "200000")
    env_ambient = build_native_claude_terminal_env(None, autocompact_tokens=250_000)
    assert CLAUDE_AUTOCOMPACT_WINDOW_ENV_VAR not in env_ambient

    monkeypatch.delenv(CLAUDE_AUTOCOMPACT_WINDOW_ENV_VAR, raising=False)
    cfg: Any = SimpleNamespace(
        env={CLAUDE_AUTOCOMPACT_WINDOW_ENV_VAR: "120000"},
        api_key_helper=None,
        subscription_auth=False,
        model="claude-opus-4-6[1m]",
    )
    env_cfg = build_native_claude_terminal_env(cfg, autocompact_tokens=250_000)
    assert env_cfg[CLAUDE_AUTOCOMPACT_WINDOW_ENV_VAR] == "120000"


def test_claude_sdk_spawn_env_and_harness_resolver(monkeypatch: pytest.MonkeyPatch) -> None:
    spec = AgentSpec(
        spec_version=1,
        name="sdk-agent",
        executor=ExecutorSpec(type="claude-sdk", model="claude-opus-4-6[1m]"),
        compaction=CompactionConfig(autocompact_tokens=220_000),
    )
    spawn_env = _build_claude_sdk_spawn_env(spec)
    assert spawn_env["HARNESS_CLAUDE_SDK_AUTOCOMPACT_TOKENS"] == "220000"

    spawn_override = _build_claude_sdk_spawn_env(spec, autocompact_tokens=180_000)
    assert spawn_override["HARNESS_CLAUDE_SDK_AUTOCOMPACT_TOKENS"] == "180000"

    spec_unset = AgentSpec(
        spec_version=1,
        name="sdk-unset",
        executor=ExecutorSpec(type="claude_sdk"),
    )
    assert _build_claude_sdk_spawn_env(spec_unset)["HARNESS_CLAUDE_SDK_AUTOCOMPACT_TOKENS"] == ""

    monkeypatch.setenv("HARNESS_CLAUDE_SDK_AUTOCOMPACT_TOKENS", "180000")
    assert claude_sdk_harness._resolve_autocompact_tokens() == 180_000
    monkeypatch.setenv("HARNESS_CLAUDE_SDK_AUTOCOMPACT_TOKENS", "")
    assert claude_sdk_harness._resolve_autocompact_tokens() is None


async def _capture_claude_sdk_turn_options(
    executor: ClaudeSDKExecutor, config: ExecutorConfig | None = None
) -> Any:
    """Return ClaudeAgentOptions built by run_turn without launching the CLI."""
    captured: dict[str, Any] = {}

    async def _capture(sdk, *, session_key, options, model):
        del sdk, session_key, model
        captured["options"] = options
        raise RuntimeError("stop after options built")

    with patch.object(executor, "_get_or_create_client", side_effect=_capture):
        with pytest.raises(RuntimeError, match="stop after options built"):
            async for _ in executor.run_turn([{"role": "user", "content": "hi"}], [], "", config):
                pass
    return captured["options"]


@pytest.mark.asyncio
async def test_claude_sdk_executor_sets_and_respects_autocompact_window(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv(CLAUDE_AUTOCOMPACT_WINDOW_ENV_VAR, raising=False)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))

    executor = ClaudeSDKExecutor(model="claude-opus-4-6[1m]", autocompact_tokens=250_000)
    options = await _capture_claude_sdk_turn_options(executor, ExecutorConfig())
    assert options.env[CLAUDE_AUTOCOMPACT_WINDOW_ENV_VAR] == "250000"

    (tmp_path / "settings.json").write_text('{"autoCompactWindow": 150000}')
    options_settings = await _capture_claude_sdk_turn_options(executor, ExecutorConfig())
    assert CLAUDE_AUTOCOMPACT_WINDOW_ENV_VAR not in options_settings.env
    (tmp_path / "settings.json").unlink()

    monkeypatch.setenv(CLAUDE_AUTOCOMPACT_WINDOW_ENV_VAR, "200000")
    options_override = await _capture_claude_sdk_turn_options(executor, ExecutorConfig())
    assert CLAUDE_AUTOCOMPACT_WINDOW_ENV_VAR not in options_override.env

    monkeypatch.delenv(CLAUDE_AUTOCOMPACT_WINDOW_ENV_VAR, raising=False)
    executor_unset = ClaudeSDKExecutor(model="claude-opus-4-6[1m]", autocompact_tokens=None)
    options_unset = await _capture_claude_sdk_turn_options(executor_unset, ExecutorConfig())
    assert CLAUDE_AUTOCOMPACT_WINDOW_ENV_VAR not in options_unset.env


def test_claude_autocompact_env_override_direct_override_check() -> None:
    assert (
        claude_autocompact_env_override(
            autocompact_tokens=200_000,
            target_env={CLAUDE_AUTOCOMPACT_WINDOW_ENV_VAR: "150000"},
            ambient_env={},
        )
        == {}
    )
    assert claude_autocompact_env_override(
        autocompact_tokens=200_000, target_env={}, ambient_env={}
    ) == {CLAUDE_AUTOCOMPACT_WINDOW_ENV_VAR: "200000"}


# ---------------------------------------------------------------------------
# Codex (codex-native) enforcement
# ---------------------------------------------------------------------------


def test_codex_autocompact_overrides_unset_set_and_user_override() -> None:
    assert codex_autocompact_overrides(None) == []
    assert codex_autocompact_overrides(250_000) == [f"{CODEX_AUTOCOMPACT_TOKEN_LIMIT_KEY}=250000"]

    # Explicit user -c override in terminal_launch_args wins.
    assert (
        codex_autocompact_overrides(
            250_000,
            terminal_launch_args=["-c", f"{CODEX_AUTOCOMPACT_TOKEN_LIMIT_KEY}=500000"],
        )
        == []
    )
    # Explicit override in existing_overrides also wins.
    assert (
        codex_autocompact_overrides(
            250_000,
            existing_overrides=[f"{CODEX_AUTOCOMPACT_TOKEN_LIMIT_KEY}=400000"],
        )
        == []
    )


def test_build_codex_native_server_wires_autocompact_tokens(tmp_path: Path) -> None:
    common = {
        "socket_path": tmp_path / "app.sock",
        "codex_home": tmp_path / "codex-home",
        "cwd": tmp_path,
        "model": None,
        "profile": None,
        "bridge_dir": tmp_path / "bridge",
        "codex_path": "/usr/bin/codex",
    }

    # Unset -> no model_auto_compact_token_limit override.
    server_unset = build_codex_native_server(**common, autocompact_tokens=None)
    assert not any(
        ov.startswith(f"{CODEX_AUTOCOMPACT_TOKEN_LIMIT_KEY}=")
        for ov in server_unset.config_overrides
    )

    # Configured -> emits model_auto_compact_token_limit=<tokens>.
    server_set = build_codex_native_server(**common, autocompact_tokens=250_000)
    assert f"{CODEX_AUTOCOMPACT_TOKEN_LIMIT_KEY}=250000" in server_set.config_overrides

    # Explicit user -c override in terminal_launch_args wins without duplication.
    server_override = build_codex_native_server(
        **common,
        autocompact_tokens=250_000,
        terminal_launch_args=["-c", f"{CODEX_AUTOCOMPACT_TOKEN_LIMIT_KEY}=600000"],
    )
    limit_overrides = [
        ov
        for ov in server_override.config_overrides
        if ov.startswith(f"{CODEX_AUTOCOMPACT_TOKEN_LIMIT_KEY}=")
    ]
    assert limit_overrides == [f"{CODEX_AUTOCOMPACT_TOKEN_LIMIT_KEY}=600000"]


def test_claude_autocompact_launch_window_beats_central_cap() -> None:
    def override(**kwargs: Any) -> dict[str, str]:
        return claude_autocompact_env_override(
            autocompact_tokens=300_000, target_env={}, ambient_env={}, **kwargs
        )

    assert override(launch_args=("--autocompact", "150k")) == {}
    assert override(launch_args=("--autocompact=150k",)) == {}
    assert override(user_settings={"autoCompactWindow": 150_000}) == {}
    assert override(launch_args=("--model", "sonnet"), user_settings={"env": {}}) == {
        CLAUDE_AUTOCOMPACT_WINDOW_ENV_VAR: "300000"
    }
    assert override() == {CLAUDE_AUTOCOMPACT_WINDOW_ENV_VAR: "300000"}
    # A flag after the separator belongs to the prompt, not to Claude.
    assert override(launch_args=("--", "--autocompact")) == {
        CLAUDE_AUTOCOMPACT_WINDOW_ENV_VAR: "300000"
    }


def test_load_role_autocompact_tokens_validates_and_ignores_missing() -> None:
    config = {
        "roles": {
            "lead": {"autocompact_tokens": 150_000},
            "bad_text": {"autocompact_tokens": "lots"},
            "bad_zero": {"autocompact_tokens": 0},
            "bad_negative": {"autocompact_tokens": -5},
            "empty": {},
            "not_a_mapping": 7,
        }
    }
    assert load_role_autocompact_tokens("lead", config) == 150_000
    for role in (
        "bad_text",
        "bad_zero",
        "bad_negative",
        "empty",
        "not_a_mapping",
        "missing",
        None,
    ):
        assert load_role_autocompact_tokens(role, config) is None
    assert load_role_autocompact_tokens("lead", {"roles": ["lead"]}) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("labels", "expected"),
    [
        ({"omni.role": "lead"}, 150_000),
        ({}, 300_000),
        ({"omni.role": "worker"}, 300_000),
        ({"omni.role": "bad"}, 300_000),
    ],
)
async def test_post_runner_session_init_picks_role_cap_over_central(
    monkeypatch: pytest.MonkeyPatch, labels: dict[str, str], expected: int
) -> None:
    monkeypatch.setenv(AUTOCOMPACT_TOKENS_ENV_VAR, "300000")
    config = {"roles": {"lead": {"autocompact_tokens": 150_000}, "bad": {"autocompact_tokens": 0}}}
    sent: list[dict[str, object]] = []

    async def post(payload: dict[str, object]) -> httpx.Response:
        sent.append(payload)
        return httpx.Response(201)

    conv = Conversation(
        id="conv_role",
        root_conversation_id="conv_role",
        created_at=1,
        updated_at=1,
        agent_id="agent_demo",
        labels=labels,
    )
    with patch("omnigent.server.server_config.load_server_config", return_value=config):
        await post_runner_session_init(conv, None, post)

    assert sent[0]["session_init"]["snapshot"]["autocompact_tokens"] == expected  # type: ignore[index]


# ---------------------------------------------------------------------------
# Codex (codex-native) enforcement
# ---------------------------------------------------------------------------


def test_codex_autocompact_overrides_unset_set_and_user_override() -> None:
    assert codex_autocompact_overrides(None) == []
    assert codex_autocompact_overrides(250_000) == [f"{CODEX_AUTOCOMPACT_TOKEN_LIMIT_KEY}=250000"]

    # Explicit user -c override in terminal_launch_args wins.
    assert (
        codex_autocompact_overrides(
            250_000,
            terminal_launch_args=["-c", f"{CODEX_AUTOCOMPACT_TOKEN_LIMIT_KEY}=500000"],
        )
        == []
    )
    # Explicit override in existing_overrides also wins.
    assert (
        codex_autocompact_overrides(
            250_000,
            existing_overrides=[f"{CODEX_AUTOCOMPACT_TOKEN_LIMIT_KEY}=400000"],
        )
        == []
    )


def test_build_codex_native_server_wires_autocompact_tokens(tmp_path: Path) -> None:
    common = {
        "socket_path": tmp_path / "app.sock",
        "codex_home": tmp_path / "codex-home",
        "cwd": tmp_path,
        "model": None,
        "profile": None,
        "bridge_dir": tmp_path / "bridge",
        "codex_path": "/usr/bin/codex",
    }

    # Unset -> no model_auto_compact_token_limit override.
    server_unset = build_codex_native_server(**common, autocompact_tokens=None)
    assert not any(
        ov.startswith(f"{CODEX_AUTOCOMPACT_TOKEN_LIMIT_KEY}=")
        for ov in server_unset.config_overrides
    )

    # Configured -> emits model_auto_compact_token_limit=<tokens>.
    server_set = build_codex_native_server(**common, autocompact_tokens=250_000)
    assert f"{CODEX_AUTOCOMPACT_TOKEN_LIMIT_KEY}=250000" in server_set.config_overrides

    # Explicit user -c override in terminal_launch_args wins without duplication.
    server_override = build_codex_native_server(
        **common,
        autocompact_tokens=250_000,
        terminal_launch_args=["-c", f"{CODEX_AUTOCOMPACT_TOKEN_LIMIT_KEY}=600000"],
    )
    limit_overrides = [
        ov
        for ov in server_override.config_overrides
        if ov.startswith(f"{CODEX_AUTOCOMPACT_TOKEN_LIMIT_KEY}=")
    ]
    assert limit_overrides == [f"{CODEX_AUTOCOMPACT_TOKEN_LIMIT_KEY}=600000"]
