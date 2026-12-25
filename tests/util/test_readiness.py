"""A held read ends the moment its signal fires, and never sleeps an interval first."""

from __future__ import annotations

import asyncio

import pytest

from omnigent.util.readiness import ReadinessSignal, hold_until
from tests.fake_clock import run_on_fake_clock


async def _hold(
    signal: ReadinessSignal,
    state: dict[str, bool],
    *,
    timeout_s: float,
    recheck_s: float | None = None,
) -> tuple[bool, float, int]:
    """Hold on ``state["ready"]``; return the value, the loop time, and the reads."""
    reads = 0

    async def read() -> bool:
        nonlocal reads
        reads += 1
        return state["ready"]

    value = await hold_until(read, bool, (signal, "key"), timeout_s=timeout_s, recheck_s=recheck_s)
    return value, asyncio.get_running_loop().time(), reads


def test_a_hold_ends_when_the_signal_fires() -> None:
    signal, state = ReadinessSignal(), {"ready": False}

    def become_ready() -> None:
        state["ready"] = True
        signal.notify("key")

    async def main() -> tuple[bool, float, int]:
        asyncio.get_running_loop().call_later(2.25, become_ready)
        return await _hold(signal, state, timeout_s=60.0)

    assert run_on_fake_clock(main()) == (True, pytest.approx(2.25), 2)


def test_an_unrelated_or_premature_signal_keeps_holding_to_the_timeout() -> None:
    signal, state = ReadinessSignal(), {"ready": False}

    async def main() -> tuple[bool, float, int]:
        loop = asyncio.get_running_loop()
        loop.call_later(1.0, signal.notify, "other")
        loop.call_later(2.0, signal.notify, "key")
        return await _hold(signal, state, timeout_s=5.0)

    # One read at the start, one for the premature signal, one at the timeout.
    assert run_on_fake_clock(main()) == (False, pytest.approx(5.0), 3)


def test_a_change_no_signal_announces_is_found_at_the_recheck() -> None:
    signal, state = ReadinessSignal(), {"ready": False}

    async def main() -> tuple[bool, float, int]:
        asyncio.get_running_loop().call_later(0.7, state.update, {"ready": True})
        return await _hold(signal, state, timeout_s=5.0, recheck_s=0.5)

    assert run_on_fake_clock(main()) == (True, pytest.approx(1.0), 3)


def test_a_change_during_the_read_is_not_missed() -> None:
    """The subscription starts before the read, so a race with it still wakes."""
    signal = ReadinessSignal()
    values = iter([False, True])

    async def read() -> bool:
        value = next(values)
        if not value:
            signal.notify("key")
        return value

    async def main() -> float:
        assert await hold_until(read, bool, (signal, "key"), timeout_s=60.0)
        return asyncio.get_running_loop().time()

    assert run_on_fake_clock(main()) == 0.0


@pytest.mark.asyncio
async def test_notify_from_another_thread_wakes_and_leaves_no_waiter() -> None:
    signal, state = ReadinessSignal(), {"ready": False}

    def become_ready() -> None:
        state["ready"] = True
        signal.notify("key")

    held = asyncio.create_task(_hold(signal, state, timeout_s=60.0))
    await asyncio.sleep(0)
    await asyncio.to_thread(become_ready)

    assert (await held)[0] is True
    assert signal._waiters == {}
