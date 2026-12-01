"""Deferred self-control: let a tool steer the session that called it, after its turn.

A tool the model calls *during* a turn (``sys_compact`` is the first) must not act on its
own session while that turn is still running: typing a slash command into a busy
terminal, or starting a second turn on a single live client, races the turn it came from.
So such a tool never talks to a harness. It schedules an async *action* here, which waits
for the turn boundary and then runs once. The action goes back through the server's public
``/v1/sessions/{id}/events`` route, which already authorises the caller, dispatches per
harness and wakes a sleeping runner, so a new self-steering tool adds one action and
no per-harness code.

The boundary is the session reporting ``idle`` on :data:`IDLE_READS` consecutive polls, so a
queued message that starts the next turn right away is not mistaken for the end.

Pending actions live in this runner process. A runner restart loses them; the model can ask again.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import httpx

_logger = logging.getLogger("omnigent.runner.self_control")

# Spacing of the status polls, and how many ``idle`` reads in a row end the turn.
BOUNDARY_POLL_S = 1.5
IDLE_READS = 2
# Longest a request waits for the turn to end before it is dropped.
BOUNDARY_MAX_WAIT_S = 30 * 60.0

SelfControlAction = Callable[[], Awaitable[None]]

# One pending action per (session, kind). Strong references keep the tasks alive.
_pending: dict[tuple[str, str], asyncio.Task[None]] = {}


@dataclass(frozen=True)
class ScheduleResult:
    """Outcome of :func:`schedule_after_turn`.

    :param replaced: ``True`` when an earlier pending action of the same kind was dropped
        in favour of this one.
    """

    replaced: bool


async def wait_for_idle(
    client: httpx.AsyncClient,
    session_id: str,
    *,
    poll_s: float = BOUNDARY_POLL_S,
    idle_reads: int = IDLE_READS,
    max_wait_s: float = BOUNDARY_MAX_WAIT_S,
) -> str:
    """Wait until the server reports *session_id* idle on *idle_reads* polls in a row.

    :param client: Authenticated server client.
    :param session_id: Session to watch, e.g. ``"conv_abc123"``.
    :param poll_s: Seconds between polls, e.g. ``1.5``.
    :param idle_reads: Consecutive idle reads that count as the turn boundary, e.g. ``2``.
    :param max_wait_s: Give up after this many seconds, e.g. ``1800.0``.
    :returns: ``"idle"``, ``"failed"`` (the session's turn failed), ``"gone"`` (no such
        session) or ``"timeout"``.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max_wait_s
    consecutive = 0
    while True:
        status: str | None = None
        try:
            response = await client.get(f"/v1/sessions/{session_id}", timeout=15.0)
        except httpx.HTTPError as exc:
            # A blip in the transport is no boundary; keep waiting until the cap.
            _logger.debug("self-control status poll failed for %s: %s", session_id, exc)
        else:
            if response.status_code == 404:
                return "gone"
            if response.is_success:
                try:
                    payload = response.json()
                except ValueError:
                    payload = None
                if isinstance(payload, dict) and isinstance(payload.get("status"), str):
                    status = payload["status"]
        if status == "failed":
            return "failed"
        consecutive = consecutive + 1 if status == "idle" else 0
        if consecutive >= idle_reads:
            return "idle"
        if loop.time() >= deadline:
            return "timeout"
        await asyncio.sleep(poll_s)


def schedule_after_turn(
    session_id: str,
    kind: str,
    action: SelfControlAction,
    *,
    server_client: httpx.AsyncClient,
    poll_s: float = BOUNDARY_POLL_S,
    idle_reads: int = IDLE_READS,
    max_wait_s: float = BOUNDARY_MAX_WAIT_S,
) -> ScheduleResult:
    """Run *action* once, after the current turn of *session_id* ends.

    Returns at once. At most one action is pending per ``(session_id, kind)``: scheduling
    again replaces the pending one, so the newest request wins. The action is dropped,
    with a log line, when the session failed, is gone, or does not go idle in time. An
    exception from the action is logged, never raised: the caller's turn is over by then.

    :param session_id: Session the tool was called from, e.g. ``"conv_abc123"``.
    :param kind: Name of the request, e.g. ``"compact"``; the coalescing key.
    :param action: Async callable run at the boundary.
    :param server_client: Authenticated server client, for the status polls.
    :returns: Whether an earlier pending action was replaced.
    """
    key = (session_id, kind)
    previous = _pending.get(key)
    replaced = previous is not None and not previous.done()
    if previous is not None:
        previous.cancel()

    async def _run() -> None:
        try:
            outcome = await wait_for_idle(
                server_client,
                session_id,
                poll_s=poll_s,
                idle_reads=idle_reads,
                max_wait_s=max_wait_s,
            )
            if outcome != "idle":
                _logger.info(
                    "self-control %s for %s dropped: session %s", kind, session_id, outcome
                )
                return
            await action()
        except asyncio.CancelledError:
            raise
        except Exception:
            _logger.warning(
                "self-control %s for %s failed", kind, session_id, exc_info=True
            )
        finally:
            if _pending.get(key) is task:
                del _pending[key]

    task = asyncio.get_running_loop().create_task(_run(), name=f"self-control-{kind}-{session_id}")
    _pending[key] = task
    return ScheduleResult(replaced=replaced)


def cancel_for_session(session_id: str) -> int:
    """Drop every pending action of *session_id*, e.g. when its runner state is torn down.

    :param session_id: Session whose requests to drop.
    :returns: How many pending actions were cancelled.
    """
    cancelled = 0
    for key in [k for k in _pending if k[0] == session_id]:
        task = _pending.pop(key)
        if not task.done():
            task.cancel()
            cancelled += 1
    return cancelled
