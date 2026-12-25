"""Wake coroutines the moment a keyed thing becomes ready, instead of polling for it."""

from __future__ import annotations

import asyncio
import contextlib
import threading
from collections.abc import Awaitable, Callable, Hashable, Iterator
from contextlib import contextmanager

# Longest one status request is held open. Callers re-ask until their own deadline.
MAX_STATUS_HOLD_S = 5.0


class ReadinessSignal:
    """Thread-safe, keyed "something changed" notifications for coroutines."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._waiters: dict[Hashable, set[asyncio.Future[None]]] = {}

    def notify(self, key: Hashable) -> None:
        """Wake everyone subscribed to *key*. Callable from any thread."""
        with self._lock:
            waiters = self._waiters.pop(key, set())
        for waiter in waiters:
            # A closed loop has nobody left to wake.
            with contextlib.suppress(RuntimeError):
                waiter.get_loop().call_soon_threadsafe(_resolve, waiter)

    @contextmanager
    def subscribe(self, key: Hashable) -> Iterator[asyncio.Future[None]]:
        """Yield a future the next :meth:`notify` for *key* resolves.

        Subscribe before reading the state, so a change in between is not missed.
        """
        waiter: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        with self._lock:
            self._waiters.setdefault(key, set()).add(waiter)
        try:
            yield waiter
        finally:
            with self._lock:
                waiters = self._waiters.get(key)
                if waiters is not None:
                    waiters.discard(waiter)
                    if not waiters:
                        del self._waiters[key]
            waiter.cancel()


def _resolve(waiter: asyncio.Future[None]) -> None:
    if not waiter.done():
        waiter.set_result(None)


async def hold_until[T](
    read: Callable[[], Awaitable[T]],
    is_settled: Callable[[T], bool],
    *signals: tuple[ReadinessSignal, Hashable],
    timeout_s: float,
    recheck_s: float | None = None,
) -> T:
    """
    Return *read*'s value once it is settled, re-reading only when a signal fires.

    :param read: Reads the current state.
    :param is_settled: Whether a value ends the wait.
    :param signals: ``(signal, key)`` pairs that announce a possible change.
    :param timeout_s: Longest wait; the last value read is returned unsettled after it.
    :param recheck_s: Also re-read this often, for changes no local signal announces
        (such as a connection held by another replica).
    :returns: The settled value, or the latest one at the timeout.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while True:
        with contextlib.ExitStack() as subscriptions:
            changed = {
                subscriptions.enter_context(signal.subscribe(key)) for signal, key in signals
            }
            value = await read()
            remaining = deadline - loop.time()
            if is_settled(value) or remaining <= 0:
                return value
            await asyncio.wait(
                changed,
                timeout=remaining if recheck_s is None else min(remaining, recheck_s),
                return_when=asyncio.FIRST_COMPLETED,
            )
