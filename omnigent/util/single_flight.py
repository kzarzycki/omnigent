"""Generation-safe per-key single-flight coordination for synchronous TTL caches."""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import cast


@dataclass
class _Flight[V]:
    """In-progress load shared by threads waiting on the same key."""

    event: threading.Event
    generation: int
    waiters: int = 0
    value: V | None = None
    error: Exception | None = None
    has_value: bool = False


class SingleFlightGroup[K, V]:
    """Coalesce concurrent cache-miss loads for the same key.

    Waiters share the leader's result only when the caller's invalidation
    generation has not advanced since the leader started; otherwise waiters
    re-enter to read fresh state after a concurrent mutation.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._flights: dict[K, _Flight[V]] = {}

    def waiter_count(self, key: K) -> int:
        """Return the number of follower threads currently attached to *key*'s flight."""
        with self._lock:
            flight = self._flights.get(key)
            return flight.waiters if flight is not None else 0

    def run(
        self,
        key: K,
        *,
        generation: Callable[[], int],
        lookup: Callable[[], V | None],
        load: Callable[[int], V],
    ) -> V:
        """Return a cached or single-flight-loaded value for *key*.

        :param key: Cache/flight key.
        :param generation: Returns the store's monotonic invalidation counter.
        :param lookup: Returns a live cached value, or ``None`` on miss.
        :param load: Fetches from the backing store given the sampled generation.
        """
        while True:
            cached = lookup()
            if cached is not None:
                return cached
            with self._lock:
                cached = lookup()
                if cached is not None:
                    return cached
                flight = self._flights.get(key)
                if flight is None:
                    flight = _Flight(event=threading.Event(), generation=generation())
                    self._flights[key] = flight
                    is_leader = True
                else:
                    flight.waiters += 1
                    is_leader = False
            if is_leader:
                try:
                    value = load(flight.generation)
                except Exception as exc:
                    flight.error = exc
                    raise
                else:
                    flight.value = value
                    flight.has_value = True
                    return value
                finally:
                    with self._lock:
                        if self._flights.get(key) is flight:
                            del self._flights[key]
                    flight.event.set()
            flight.event.wait()
            if flight.error is not None:
                # Wrap per waiter so concurrent threads never share one traceback object.
                raise RuntimeError(f"single-flight load failed: {flight.error}") from flight.error
            if flight.has_value and generation() == flight.generation:
                return cast(V, flight.value)
