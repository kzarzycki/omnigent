"""Run a coroutine on an event loop whose clock jumps instead of sleeping."""

from __future__ import annotations

import asyncio
import selectors
from collections.abc import Coroutine, Mapping
from typing import Any


class _JumpingSelector(selectors.BaseSelector):
    """Advance the clock by each wait the loop asks for, then poll without blocking."""

    def __init__(self) -> None:
        self._real = selectors.DefaultSelector()
        self.now = 0.0

    def select(
        self, timeout: float | None = None
    ) -> list[tuple[selectors.SelectorKey, selectors._EventMask]]:
        ready = self._real.select(0)
        if ready or timeout == 0:
            return ready
        if timeout is None:
            raise AssertionError("the loop would wait forever: no timer or callback is pending")
        self.now += max(timeout, 0.0)
        return ready

    def register(self, fileobj: Any, events: int, data: Any = None) -> selectors.SelectorKey:
        return self._real.register(fileobj, events, data)

    def unregister(self, fileobj: Any) -> selectors.SelectorKey:
        return self._real.unregister(fileobj)

    def get_map(self) -> Mapping[Any, selectors.SelectorKey]:
        return self._real.get_map()

    def close(self) -> None:
        self._real.close()


def run_on_fake_clock[T](main: Coroutine[Any, Any, T]) -> T:
    """
    Run *main* to completion; ``loop.time()`` starts near 0 and moves only by timers.

    The elapsed loop time is therefore exactly the time the code would have slept.
    Not for code that waits on threads or sockets, which take no fake time.
    """
    selector = _JumpingSelector()

    class _Loop(asyncio.SelectorEventLoop):
        def time(self) -> float:
            return selector.now

    with asyncio.Runner(loop_factory=lambda: _Loop(selector)) as runner:
        return runner.run(main)
