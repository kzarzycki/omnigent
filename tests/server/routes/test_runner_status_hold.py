"""``GET /v1/runners/{id}/status?wait_s=`` is woken by the tunnel, not by polling."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from types import SimpleNamespace
from typing import cast

import httpx
import pytest
from fastapi import FastAPI

from omnigent.runner.transports.ws_tunnel.frames import HelloFrame
from omnigent.runner.transports.ws_tunnel.registry import TunnelRegistry, WebSocketLike
from omnigent.server.auth import AuthProvider
from omnigent.server.host_registry import RunnerExitReports
from omnigent.server.routes.runner_tunnel import create_runner_tunnel_router
from tests.fake_clock import run_on_fake_clock

_RUNNER_ID = "runner_0123456789abcdef"


def _held_status(
    change: Callable[[TunnelRegistry, RunnerExitReports], object],
    *,
    user_id: str | None = None,
    wait_s: float = 5.0,
) -> tuple[dict[str, object], float]:
    """Hold a status request, apply *change* 1.3 s in, return the body and loop time."""
    registry, reports = TunnelRegistry(), RunnerExitReports()
    auth = (
        cast(AuthProvider, SimpleNamespace(get_user_id=lambda _request: user_id))
        if user_id is not None
        else None
    )
    app = FastAPI()
    app.include_router(
        create_runner_tunnel_router(registry, auth_provider=auth, runner_exit_reports=reports),
        prefix="/v1",
    )

    async def main() -> tuple[dict[str, object], float]:
        loop = asyncio.get_running_loop()
        loop.call_later(1.3, change, registry, reports)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://server") as client:
            response = await client.get(
                f"/v1/runners/{_RUNNER_ID}/status", params={"wait_s": wait_s}
            )
        assert response.status_code == 200, response.text
        return response.json(), loop.time()

    return run_on_fake_clock(main())


def _connect(owner: str | None) -> Callable[[TunnelRegistry, RunnerExitReports], object]:
    hello = HelloFrame(runner_version="0", frame_protocol_version=1, harnesses=[])
    return lambda registry, _reports: registry.register(
        _RUNNER_ID, cast(WebSocketLike, SimpleNamespace()), hello, owner=owner
    )


def test_the_answer_comes_the_moment_the_tunnel_registers() -> None:
    body, elapsed = _held_status(_connect(None))
    assert body == {"runner_id": _RUNNER_ID, "online": True}
    assert elapsed == pytest.approx(1.3)


def test_a_reported_death_ends_the_hold_with_its_cause() -> None:
    body, elapsed = _held_status(
        lambda _registry, reports: reports.record(_RUNNER_ID, "exited with code 1", owner=None)
    )
    assert body == {"runner_id": _RUNNER_ID, "online": False, "error": "exited with code 1"}
    assert elapsed == pytest.approx(1.3)


def test_another_users_runner_is_held_like_a_missing_one() -> None:
    """Neither the body nor the timing tells a caller the runner exists."""
    body, elapsed = _held_status(_connect("bob@example.com"), user_id="alice@example.com")
    assert body == {"runner_id": _RUNNER_ID, "online": False}
    assert elapsed == pytest.approx(5.0)


def test_without_wait_the_answer_is_immediate() -> None:
    body, elapsed = _held_status(_connect(None), wait_s=0.0)
    assert body == {"runner_id": _RUNNER_ID, "online": False}
    assert elapsed == 0.0
