"""Per-harness and per-model default permission modes for new sessions."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
from httpx import ASGITransport

from omnigent.harnesses.antigravity_native.launch import build_agy_launch
from omnigent.runner.tool_dispatch import _session_permission_mode
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.default_permission_modes import (
    DEFAULT_PERMISSION_MODES_KEY,
    load_default_permission_modes,
)
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from tests.server.helpers import create_test_agent


def test_shipped_defaults_bypass_antigravity_native_only() -> None:
    defaults = load_default_permission_modes({})

    assert defaults.resolve(harness="antigravity-native") == "skip"
    assert defaults.resolve(harness="agy-native") == "skip"
    assert defaults.resolve(harness="claude-native") is None
    assert defaults.resolve(harness="codex-native") is None
    assert defaults.resolve(harness="cursor-native") is None
    assert defaults.resolve(harness="devin-native") is None
    assert defaults.resolve(harness="acp") is None


def test_lookup_order_explicit_model_harness_null() -> None:
    defaults = load_default_permission_modes(
        {
            DEFAULT_PERMISSION_MODES_KEY: {
                "harnesses": {
                    "claude-native": "acceptEdits",
                    "antigravity-native": "skip",
                },
                "models": {
                    "fixture-model-opus": "bypassPermissions",
                    "fixture-model-safe": "default",
                },
            }
        }
    )

    # 1. Explicit permission_mode wins over model and harness defaults.
    assert (
        defaults.resolve(
            harness="claude-native",
            model="fixture-model-opus",
            explicit_mode="plan",
        )
        == "plan"
    )
    # 2. Explicit terminal_launch_args (including empty list) wins over defaults.
    assert (
        defaults.resolve(
            harness="antigravity-native",
            model="fixture-model-opus",
            explicit_launch_args=[],
        )
        == "default"
    )
    # 3. Model default beats harness default (case-insensitive and ignoring [1m] suffix).
    assert (
        defaults.resolve(
            harness="claude-native",
            model="Fixture-Model-Opus[1m]",
        )
        == "bypassPermissions"
    )
    assert (
        defaults.resolve(
            harness="antigravity-native",
            model="fixture-model-safe",
        )
        == "default"
    )
    # 4. Harness default beats null fallback.
    assert defaults.resolve(harness="claude-native", model="fixture-model-other") == "acceptEdits"
    # 5. Null fallback when neither model nor harness default applies.
    assert defaults.resolve(harness="cursor-native", model="fixture-model-other") is None


def test_config_can_clear_shipped_default_and_normalize_aliases() -> None:
    cleared = load_default_permission_modes(
        {DEFAULT_PERMISSION_MODES_KEY: {"harnesses": {"antigravity-native": None}}}
    )
    assert cleared.resolve(harness="antigravity-native") is None

    aliased = load_default_permission_modes(
        {
            DEFAULT_PERMISSION_MODES_KEY: {
                "harnesses": {"agy-native": "bypass"},
                "models": {"fixture-model-a": "bypassPermissions"},
            }
        }
    )
    assert aliased.resolve(harness="antigravity-native") == "skip"
    assert aliased.resolve(harness="antigravity-native", model="fixture-model-a") == "skip"


def _make_app(tmp_path: Path, server_config: dict[str, Any] | None = None):
    db_uri = f"sqlite:///{tmp_path / 'test.db'}"
    artifact_store = LocalArtifactStore(tmp_path / "artifacts")
    return create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        server_config=server_config if server_config is not None else {},
    )


async def _create_harness_agent(client: httpx.AsyncClient, harness: str) -> dict[str, Any]:
    return await create_test_agent(
        client,
        executor={"type": "omnigent", "config": {"harness": harness}},
        include_llm=False,
    )


@pytest.mark.asyncio
async def test_ui_shaped_antigravity_native_create_resolves_to_bypass_and_launches_with_flag(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "omnigent.harnesses.antigravity_native.launch.agy_binary_path",
        lambda: "/usr/bin/agy",
    )
    app = _make_app(tmp_path)
    async with httpx.AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        info_resp = await client.get("/v1/info")
        assert info_resp.status_code == 200
        assert info_resp.json()["default_permission_modes"] == {
            "harnesses": {"antigravity-native": "skip"},
            "models": {},
        }

        agent = await _create_harness_agent(client, "antigravity-native")
        # UI-shaped POST /v1/sessions: wrapper label, no permission_mode, no terminal_launch_args.
        resp = await client.post(
            "/v1/sessions",
            json={
                "agent_id": agent["id"],
                "labels": {"omnigent.wrapper": "antigravity-native-ui"},
                "initial_items": [],
            },
        )
        assert resp.status_code == 201, resp.text
        created = resp.json()
        assert created["terminal_launch_args"] == ["--dangerously-skip-permissions"]

        get_resp = await client.get(f"/v1/sessions/{created['id']}")
        assert get_resp.status_code == 200
        snap = get_resp.json()
        assert snap["terminal_launch_args"] == ["--dangerously-skip-permissions"]
        assert _session_permission_mode(snap) == "bypassPermissions"

        argv, _env = build_agy_launch(
            conversation_id=None,
            model=None,
            resume=False,
            permission_mode=None,
            headless=False,
            extra_args=tuple(snap["terminal_launch_args"]),
        )
        assert "--dangerously-skip-permissions" in argv


@pytest.mark.asyncio
async def test_post_sessions_lookup_order_explicit_model_harness_null(tmp_path: Path) -> None:
    app = _make_app(
        tmp_path,
        server_config={
            DEFAULT_PERMISSION_MODES_KEY: {
                "harnesses": {
                    "antigravity-native": "skip",
                    "claude-native": "acceptEdits",
                },
                "models": {
                    "fixture-model-safe": "default",
                    "fixture-model-auto": "auto",
                },
            }
        },
    )
    async with httpx.AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        agy_agent = await _create_harness_agent(client, "antigravity-native")
        claude_agent = await _create_harness_agent(client, "claude-native")
        cursor_agent = await _create_harness_agent(client, "cursor-native")

        # Explicit terminal_launch_args=[] ("Ask every time") beats harness default "skip".
        explicit_empty = await client.post(
            "/v1/sessions",
            json={"agent_id": agy_agent["id"], "terminal_launch_args": [], "initial_items": []},
        )
        assert explicit_empty.status_code == 201, explicit_empty.text
        assert explicit_empty.json()["terminal_launch_args"] == []
        assert _session_permission_mode(explicit_empty.json()) is None

        # Explicit permission_mode="default" beats harness default "skip".
        explicit_mode = await client.post(
            "/v1/sessions",
            json={
                "agent_id": agy_agent["id"],
                "permission_mode": "default",
                "initial_items": [],
            },
        )
        assert explicit_mode.status_code == 201, explicit_mode.text
        assert explicit_mode.json()["terminal_launch_args"] is None

        # Model default "default" beats harness default "skip" on antigravity-native.
        model_default_agy = await client.post(
            "/v1/sessions",
            json={
                "agent_id": agy_agent["id"],
                "model_override": "fixture-model-safe",
                "initial_items": [],
            },
        )
        assert model_default_agy.status_code == 201, model_default_agy.text
        assert model_default_agy.json()["terminal_launch_args"] is None

        # Model default "auto" beats harness default "acceptEdits" on claude-native.
        model_default_claude = await client.post(
            "/v1/sessions",
            json={
                "agent_id": claude_agent["id"],
                "model_override": "fixture-model-auto",
                "initial_items": [],
            },
        )
        assert model_default_claude.status_code == 201, model_default_claude.text
        assert model_default_claude.json()["terminal_launch_args"] == [
            "--permission-mode",
            "auto",
        ]

        # Harness default "acceptEdits" applies when model has no override.
        harness_default_claude = await client.post(
            "/v1/sessions",
            json={"agent_id": claude_agent["id"], "initial_items": []},
        )
        assert harness_default_claude.status_code == 201, harness_default_claude.text
        assert harness_default_claude.json()["terminal_launch_args"] == [
            "--permission-mode",
            "acceptEdits",
        ]

        # Unconfigured harness keeps null fallback (today's behaviour).
        null_fallback = await client.post(
            "/v1/sessions",
            json={"agent_id": cursor_agent["id"], "initial_items": []},
        )
        assert null_fallback.status_code == 201, null_fallback.text
        assert null_fallback.json()["terminal_launch_args"] is None
