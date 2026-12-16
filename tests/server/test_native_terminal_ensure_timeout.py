"""The server's native-terminal ensure budget must outlast the runner's agy cold start."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import httpx

from omnigent.runner.native import orchestration as runner_orchestration
from omnigent.server.routes._sessions import orchestration as server_orchestration


def test_ensure_timeout_exceeds_agy_cold_start_window() -> None:
    """A healthy agy cold start (port poll + model settle) must finish inside the ensure budget."""
    cold_start_s = (
        runner_orchestration._AGY_COLD_START_PORT_TIMEOUT_S
        + runner_orchestration._AGY_COLD_START_MODEL_STABILIZATION_S
    )
    assert cold_start_s < server_orchestration._NATIVE_TERMINAL_ENSURE_TIMEOUT_S


async def test_ensure_request_uses_the_ensure_timeout_budget(monkeypatch: Any) -> None:
    """The ensure POST to the runner carries the shared budget, not a hard-coded 10 s."""
    seen: dict[str, Any] = {}

    class _Client:
        async def post(self, url: str, **kwargs: Any) -> httpx.Response:
            seen["timeout"] = kwargs.get("timeout")
            return httpx.Response(200, json={})

    monkeypatch.setattr(
        server_orchestration,
        "_native_terminal_runtime",
        lambda _conv: ("Antigravity", None, "antigravity-native"),
    )
    conv = SimpleNamespace(host_id=None, runner_id=None)
    await server_orchestration._ensure_native_terminal_ready(
        _Client(),  # type: ignore[arg-type]
        "sess-1",
        conv,  # type: ignore[arg-type]
    )
    assert seen["timeout"] == server_orchestration._NATIVE_TERMINAL_ENSURE_TIMEOUT_S
