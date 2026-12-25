"""Native session init overlaps independent steps, and lookups wake on the terminal."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from omnigent.entities.session_resources import SessionResourceView
from omnigent.runner import create_runner_app
from omnigent.runner.resource_registry import SessionResourceRegistry
from omnigent.spec.types import AgentSpec, ExecutorSpec
from omnigent.terminals import TerminalRegistry
from tests.budgets import budget
from tests.runner.conftest import (
    _FakeProcessManager,
    _runner_client,
    _ScriptedHarnessClient,
)
from tests.runner.helpers import NullServerClient


@pytest.mark.parametrize("harness_starts", [True, False])
@pytest.mark.asyncio
async def test_session_init_starts_the_harness_and_its_terminal_together(
    harness_starts: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Session init overlaps the harness process with the native terminal launch.

    Each side here waits for the other to begin, so starting them one after the
    other would never finish. A harness that fails to start still fails the
    init, and leaves no terminal behind.
    """
    harness_began, terminal_began = asyncio.Event(), asyncio.Event()

    class _Manager(_FakeProcessManager):
        async def get_client(self, conversation_id: str, harness: str, env: Any = None) -> Any:
            harness_began.set()
            await asyncio.wait_for(terminal_began.wait(), timeout=budget(5.0))
            if not harness_starts:
                raise RuntimeError("exited during spawn")
            return await super().get_client(conversation_id, harness, env)

    async def _launch(ctx: Any) -> SessionResourceView:
        terminal_began.set()
        await asyncio.wait_for(harness_began.wait(), timeout=budget(5.0))
        return SessionResourceView(
            id="terminal_goose_main", type="terminal", session_id=ctx.session_id, name="goose:main"
        )

    closed: list[tuple[str, str]] = []

    async def _close(_self: Any, session_id: str, terminal_id: str) -> bool:
        closed.append((session_id, terminal_id))
        return True

    async def _resolver(_agent_id: str, _session_id: str | None = None) -> AgentSpec:
        return AgentSpec(
            spec_version=1,
            name="goose_code",
            executor=ExecutorSpec(type="omnigent", config={"harness": "goose-native"}),
        )

    monkeypatch.setattr("omnigent.runner.native._launch_goose", _launch)
    monkeypatch.setattr(SessionResourceRegistry, "close_terminal", _close)
    session_id = "d5b1e6f2a9d84e0b8f3a7c5d2e1b9a61"
    app = create_runner_app(
        process_manager=_Manager(_ScriptedHarnessClient([])),  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
        terminal_registry=TerminalRegistry(),
    )
    async with _runner_client(app) as client:
        created = await client.post(
            "/v1/sessions",
            json={"session_id": session_id, "agent_id": "9a3f0c1e7b2d4e6f8a0b1c2d3e4f5a6b"},
        )

    if harness_starts:
        assert created.status_code == 201, created.text
        assert closed == []
    else:
        assert created.status_code == 503, created.text
        assert created.json()["error"] == "harness_spawn_failed"
        assert closed == [(session_id, "terminal_goose_main")]


@pytest.mark.asyncio
async def test_terminal_lookup_hold_ends_when_the_terminal_starts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``wait_s`` holds a missing terminal's lookup until the launch announces it."""
    session_id = "e6b1e6f2a9d84e0b8f3a7c5d2e1b9a62"
    registry = SessionResourceRegistry(terminal_registry=TerminalRegistry())
    lookups: list[SessionResourceView | None] = []
    started: list[SessionResourceView] = []

    async def _lookup(_session_id: str, _terminal_id: str) -> SessionResourceView | None:
        lookups.append(started[0] if started else None)
        if not started:
            started.append(
                SessionResourceView(
                    id="terminal_claude_main",
                    type="terminal",
                    session_id=session_id,
                    name="claude:main",
                )
            )
            asyncio.get_running_loop().call_soon(registry.terminal_started.notify, session_id)
        return lookups[-1]

    monkeypatch.setattr(registry, "get_terminal_resource", _lookup)
    app = create_runner_app(
        process_manager=_FakeProcessManager(_ScriptedHarnessClient([])),  # type: ignore[arg-type]
        server_client=NullServerClient(),  # type: ignore[arg-type]
        resource_registry=registry,
    )
    async with _runner_client(app) as client:
        found = await client.get(
            f"/v1/sessions/{session_id}/resources/terminals/terminal_claude_main",
            params={"wait_s": 5.0},
        )

    assert found.status_code == 200, found.text
    # One miss, one hit: the signal ended the hold, not a repeated lookup.
    assert [view is not None for view in lookups] == [False, True]
