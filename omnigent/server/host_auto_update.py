"""Start the update of an outdated host that asked for it, once its sessions are idle.

A host whose owner turned on ``host.auto_update`` sends ``host.request_update``
at every check. The server knows the target build and what each session is doing,
so it decides, and an update it starts is the one a click on "Update now" starts:
the host runs its own configured updater and the banner shows the progress.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Sequence

from omnigent.entities.conversation import Conversation
from omnigent.server.host_registry import HostConnection, HostRegistry
from omnigent.server.routes.hosts import (
    _host_update,
    _settle_update_progress,
    start_host_update,
)
from omnigent.server.stale_runner_replacement import (
    ReplacementDeps,
    _old_runner_background_blocker,
    busy_reason,
)

_logger = logging.getLogger(__name__)

# An update that ended without landing on the target is not started again on its
# own for this long, so a bad build can't restart the host at every check.
RETRY_AFTER_S = 3600.0


def _due_target(
    host_registry: HostRegistry, host_id: str, conn: HostConnection
) -> tuple[str | None, str]:
    """The build to update to now, or ``None`` and why not."""
    _settle_update_progress(host_registry, host_id, conn)
    progress = host_registry.update_progress(host_id)
    update = _host_update(conn.hello, progress)
    if update is None:
        return None, "up_to_date"
    if not update["can_update"]:
        return None, "no_updater"
    # The public progress is only of this target, and drops an expired "updating".
    if progress is not None and update["progress"] is not None:
        if update["progress"]["state"] == "updating":
            return None, "already_updating"
        if time.time() - float(progress.get("at", 0)) < RETRY_AFTER_S:
            return None, "tried_recently"
    return str(update["target"]), ""


def _sessions_on(runner_ids: Sequence[str], deps: ReplacementDeps) -> list[Conversation]:
    return [
        conv
        for runner_id in runner_ids
        for conv in deps.store.list_conversations_by_runner_id(runner_id)
    ]


def _busy_session(runner_ids: Sequence[str], deps: ReplacementDeps) -> str | None:
    return next(
        (
            reason
            for conv in _sessions_on(runner_ids, deps)
            if (reason := busy_reason(conv, deps)) is not None
        ),
        None,
    )


async def auto_update_host(
    host_registry: HostRegistry,
    host_id: str,
    runner_ids: Sequence[str],
    deps: ReplacementDeps,
) -> str | None:
    """Start *host_id*'s update if it is outdated and none of its sessions is busy.

    :param host_registry: Live host connections and their update progress.
    :param host_id: The host that asked.
    :param runner_ids: Runners alive on it.
    :param deps: Session state readers.
    :returns: ``None`` when the update was started, else why not, e.g.
        ``"turn_running"``: the host asks again at its next check.
    """
    conn = host_registry.get(host_id)
    if conn is None:
        return "host_offline"
    target, reason = _due_target(host_registry, host_id, conn)
    if target is None:
        return reason
    if (busy := await asyncio.to_thread(_busy_session, runner_ids, deps)) is not None:
        return busy
    # The stored background flag lags, so ask each runner. One that can't answer counts as busy.
    sessions = await asyncio.to_thread(_sessions_on, runner_ids, deps)
    if (busy := await _old_runner_background_blocker(sessions, deps)) is not None:
        return busy
    # The runners took time to answer: a turn, a click or a disconnect may have come meanwhile.
    if (busy := await asyncio.to_thread(_busy_session, runner_ids, deps)) is not None:
        return busy
    if host_registry.get(host_id) is not conn:
        return "host_offline"
    target, reason = _due_target(host_registry, host_id, conn)
    if target is None:
        return reason
    try:
        start_host_update(host_registry, host_id, conn, target)
    except ConnectionError:
        return "host_offline"
    _logger.info("Host %s is idle and outdated: updating it to %s", host_id, target)
    return None
