"""The deferred self-control seam runs an action once, after the session's turn ends."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator

import httpx
import pytest

from omnigent.runner import self_control


def _server(statuses: list[str | int]) -> tuple[httpx.AsyncClient, list[str]]:
    """Return a client whose status polls answer *statuses* in turn (then repeat the last).

    An int entry is an HTTP status for the poll (e.g. ``404``). The list records each poll.
    """
    polls: list[str] = []
    remaining = list(statuses)

    def handler(request: httpx.Request) -> httpx.Response:
        entry = remaining.pop(0) if len(remaining) > 1 else remaining[0]
        polls.append(str(entry))
        if isinstance(entry, int):
            return httpx.Response(entry)
        return httpx.Response(200, json={"id": "conv_1", "status": entry})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://test")
    return client, polls


@pytest.fixture(autouse=True)
def _no_leftover_tasks() -> Iterator[None]:
    yield
    self_control._pending.clear()


async def _drain() -> None:
    await asyncio.gather(*list(self_control._pending.values()), return_exceptions=True)


async def test_the_action_waits_for_two_idle_reads_in_a_row() -> None:
    client, polls = _server(["running", "idle", "running", "idle", "idle"])
    ran: list[int] = []

    async def action() -> None:
        ran.append(len(polls))

    result = self_control.schedule_after_turn(
        "conv_1", "compact", action, server_client=client, poll_s=0.001
    )
    await _drain()

    assert result.replaced is False
    # One idle read between two running ones is not a boundary; the action ran
    # only after the last two reads, and exactly once.
    assert ran == [5]


async def test_scheduling_again_before_the_boundary_replaces_the_pending_action() -> None:
    client, _ = _server(["running", "running", "idle"])
    ran: list[str] = []

    async def first() -> None:
        ran.append("first")

    async def second() -> None:
        ran.append("second")

    one = self_control.schedule_after_turn(
        "conv_1", "compact", first, server_client=client, poll_s=0.001
    )
    two = self_control.schedule_after_turn(
        "conv_1", "compact", second, server_client=client, poll_s=0.001
    )
    await _drain()

    assert (one.replaced, two.replaced) == (False, True)
    assert ran == ["second"]


async def test_kinds_and_sessions_are_independent() -> None:
    client, _ = _server(["idle"])
    ran: list[str] = []

    def _action(label: str):
        async def action() -> None:
            ran.append(label)

        return action

    for session_id, kind in (("conv_1", "compact"), ("conv_1", "other"), ("conv_2", "compact")):
        self_control.schedule_after_turn(
            session_id, kind, _action(f"{session_id}/{kind}"), server_client=client, poll_s=0.001
        )
    await _drain()

    assert sorted(ran) == ["conv_1/compact", "conv_1/other", "conv_2/compact"]


@pytest.mark.parametrize("statuses", [["running", "failed"], [404]], ids=["failed", "gone"])
async def test_a_failed_or_missing_session_drops_the_action(statuses: list[str | int]) -> None:
    client, _ = _server(statuses)
    ran: list[str] = []

    async def action() -> None:
        ran.append("ran")

    self_control.schedule_after_turn(
        "conv_1", "compact", action, server_client=client, poll_s=0.001
    )
    await _drain()

    assert ran == []


async def test_a_session_that_never_goes_idle_drops_the_action_at_the_cap() -> None:
    client, _ = _server(["running"])
    ran: list[str] = []

    async def action() -> None:
        ran.append("ran")

    self_control.schedule_after_turn(
        "conv_1", "compact", action, server_client=client, poll_s=0.001, max_wait_s=0.02
    )
    await _drain()

    assert ran == []
    assert self_control._pending == {}


async def test_a_failing_action_is_logged_and_forgotten(
    caplog: pytest.LogCaptureFixture,
) -> None:
    client, _ = _server(["idle"])

    async def action() -> None:
        raise RuntimeError("boom")

    self_control.schedule_after_turn(
        "conv_1", "compact", action, server_client=client, poll_s=0.001
    )
    await _drain()

    assert "self-control compact for conv_1 failed" in caplog.text
    assert self_control._pending == {}


async def test_cancelling_a_session_drops_its_pending_actions() -> None:
    client, _ = _server(["running"])
    ran: list[str] = []

    async def action() -> None:
        ran.append("ran")

    self_control.schedule_after_turn(
        "conv_1", "compact", action, server_client=client, poll_s=0.001
    )
    self_control.schedule_after_turn(
        "conv_2", "compact", action, server_client=client, poll_s=0.001
    )

    assert self_control.cancel_for_session("conv_1") == 1
    assert [key[0] for key in self_control._pending] == ["conv_2"]
    self_control.cancel_for_session("conv_2")
    await asyncio.sleep(0.01)
    assert ran == []
