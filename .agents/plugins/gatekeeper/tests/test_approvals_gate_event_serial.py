"""approvals.py: `gate` events are written one at a time, so a step's first beat and its repeating beat never read the
same seq and write it twice (seen as `[1, 2, 3, 4, 4, ...]` in test_gate_waiting_beats on a loaded host, #4239)."""

from __future__ import annotations

import threading
from typing import Any

import pytest
from approvals_harness import approvals


class Watched:
    """gate_event_lock, telling the test when a writer has reached it."""

    def __init__(self, lock: Any) -> None:
        self.lock, self.reached = lock, threading.Semaphore(0)

    def __enter__(self) -> None:
        self.reached.release()
        self.lock.acquire()

    def __exit__(self, *_: object) -> None:
        self.lock.release()


# coordinates two real writer threads with events, a semaphore, and timed joins so the second reaches the lock while
# the first still holds it
@pytest.mark.slow
def test_a_second_gate_event_waits_for_the_first_to_be_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lock = Watched(approvals.gate_event_lock)
    monkeypatch.setattr(approvals, "gate_event_lock", lock)
    calls: list[str] = []
    inside, entered, release = [0], threading.Event(), threading.Event()
    overlapped = [False]

    def emit(kind: str, branch: str, state: str, **_: Any) -> str:
        inside[0] += 1
        overlapped[0] |= inside[0] > 1
        calls.append(state)
        entered.set()
        release.wait(10)  # the first writer holds on until the test lets it go
        inside[0] -= 1
        return "c" * 40

    monkeypatch.setattr(approvals.loop_events, "emit", emit)
    first = threading.Thread(target=approvals.gate_event, args=("claude/x", "waiting"))
    first.start()
    assert entered.wait(10)
    second = threading.Thread(target=approvals.gate_event, args=("claude/x", "waiting"))
    second.start()
    assert lock.reached.acquire(timeout=10) and lock.reached.acquire(
        timeout=10
    )  # both writers reached the lock
    assert calls == ["waiting"]  # the second waits at it while the first writes
    release.set()
    first.join(10)
    second.join(10)
    assert calls == ["waiting", "waiting"] and not overlapped[0]
