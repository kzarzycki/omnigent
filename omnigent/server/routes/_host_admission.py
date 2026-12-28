"""Refuse a session launch on a host that is at its configured capacity.

A host's ``config.yaml`` may set ``host.max_load`` (1-minute load average) and
``host.max_running_sessions``; it reports both in its hello frame. Capability placement
already skips a host over its limit; this module applies the same limits to a launch on a
host the caller named, and to a scheduled task pinned to one, so a shared workstation
cannot be saturated by explicit starts either.
"""

from __future__ import annotations

from typing import Any

from omnigent.errors import ErrorCode, OmnigentError


def host_load_1m(conn: Any) -> float | None:
    """The host's last reported 1-minute load average, or ``None`` if it sent none."""
    resources = getattr(conn, "resources", None)
    return None if resources is None else float(resources.load_1m)


def count_running_sessions(
    conversation_store: Any,
    host_id: str,
    *,
    exclude_session_id: str | None = None,
) -> int:
    """Count the non-archived sessions running or waiting on *host_id*, whoever owns them.

    :param conversation_store: Store to read the host's sessions from.
    :param host_id: Host to count, e.g. ``"host_a1b2"``.
    :param exclude_session_id: A session not to count, e.g. the one being launched.
    :returns: The number of running sessions.
    """
    from omnigent.server.routes._sessions.common import _session_status_cache
    from omnigent.server.routes._sessions.helpers import _session_status_from_cache

    cached_running = [
        sid for sid, status in _session_status_cache.items() if status in ("running", "waiting")
    ]
    candidates = conversation_store.list_unarchived_host_running_sessions(
        [host_id], extra_session_ids=cached_running
    )
    return sum(
        1
        for session_id, _root_id, _host_id, db_status in candidates
        if session_id != exclude_session_id
        and _session_status_from_cache(session_id, db_status) == "running"
    )


def capacity_refusal(
    *,
    host_name: str,
    load: float | None,
    running_sessions: int,
    max_load: float | None,
    max_running_sessions: int | None,
) -> str | None:
    """The reason a host with these numbers takes no new session, or ``None`` if it has room.

    :param host_name: Name shown to the caller, e.g. ``"workstation"``.
    :param load: Reported 1-minute load, or ``None`` when the host sent none.
    :param running_sessions: Sessions running on the host now.
    :param max_load: ``host.max_load``, or ``None`` for no limit.
    :param max_running_sessions: ``host.max_running_sessions``, or ``None`` for no limit.
    """
    if max_running_sessions is not None and running_sessions >= max_running_sessions:
        return (
            f"host {host_name!r} is at its max_running_sessions "
            f"(running {running_sessions}, max_running_sessions {max_running_sessions})"
        )
    if max_load is not None and load is not None and load >= max_load:
        return f"host {host_name!r} is at its max_load (load {load:g}, max_load {max_load:g})"
    return None


def require_host_capacity(
    *,
    host: Any,
    conn: Any,
    host_registry: Any,
    conversation_store: Any,
    session_id: str | None,
) -> None:
    """Raise when *host* is at its ``max_load`` or ``max_running_sessions``.

    :param host: The stored host row; ``name`` and ``host_id`` label the refusal.
    :param conn: The host's live connection, for its reported load.
    :param host_registry: Holds the limits the host reported.
    :param conversation_store: Counts the sessions running on the host.
    :param session_id: The session being launched, not counted against the host, or
        ``None`` before a create has stored one.
    :raises OmnigentError: ``HOST_AT_CAPACITY`` (503) naming the host, its current value
        and the configured limit.
    """
    # A registry that reports no placement (a bare test double) has no limits to enforce.
    host_placement = getattr(host_registry, "host_placement", None)
    if host_placement is None:
        return
    placement = host_placement(host.host_id)
    if placement.max_load is None and placement.max_running_sessions is None:
        return
    running = (
        count_running_sessions(conversation_store, host.host_id, exclude_session_id=session_id)
        if placement.max_running_sessions is not None
        else 0
    )
    reason = capacity_refusal(
        host_name=host.name or host.host_id,
        load=host_load_1m(conn),
        running_sessions=running,
        max_load=placement.max_load,
        max_running_sessions=placement.max_running_sessions,
    )
    if reason is not None:
        raise OmnigentError(reason, code=ErrorCode.HOST_AT_CAPACITY)
