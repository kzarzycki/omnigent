"""Poll steps for waits on a terminal pane that checks its condition before it sleeps."""

from __future__ import annotations

from collections.abc import Iterator

# A tmux capture takes about 3 ms, so the first steps can be this short.
_FIRST_STEP_S = 0.01


def pane_poll_steps(cap_s: float) -> Iterator[float]:
    """
    Yield the sleeps between checks: 10 ms, doubling up to *cap_s*.

    A pane that reacts at once is seen at once, while a slow one is polled no more
    often than the caller's own interval.

    :param cap_s: The longest step, e.g. ``0.15``.
    """
    step_s = min(_FIRST_STEP_S, cap_s)
    while True:
        yield step_s
        step_s = min(step_s * 2, cap_s)
