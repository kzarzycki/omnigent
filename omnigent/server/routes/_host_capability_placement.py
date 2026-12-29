"""Pick or check the host a session create lands on from its ``required_capabilities``.

Capability tags are opaque strings here: they are compared with what a host
reported (see :mod:`omnigent.host_capabilities`), never interpreted.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

from fastapi import HTTPException

from omnigent.host_capabilities import missing_needs
from omnigent.server.routes._host_admission import (
    capacity_refusal,
    count_running_sessions,
    host_load_1m,
)
from omnigent.stores.host_store import host_is_live

_host_load = host_load_1m


def _capacity_refusal_for(
    host: Any,
    conn: Any,
    host_registry: Any,
    conversation_store: Any | None,
    cloud_bridge: bool,
) -> str | None:
    """Why *host* takes no new session (``max_load`` / ``max_running_sessions``), or ``None``."""
    placement = host_registry.host_placement(host.host_id)
    max_running = None if cloud_bridge else placement.max_running_sessions
    running = 0
    if max_running is not None and conversation_store is not None:
        running = count_running_sessions(conversation_store, host.host_id)
    return capacity_refusal(
        host_name=host.name or host.host_id,
        load=host_load_1m(conn),
        running_sessions=running,
        max_load=placement.max_load,
        max_running_sessions=max_running,
    )


async def resolve_capability_host(
    *,
    required_capabilities: list[str],
    host_id: str | None,
    user_id: str | None,
    host_store: Any | None,
    host_registry: Any | None,
    conversation_store: Any | None = None,
    machine_access: Any | None = None,
    host_check: Callable[[Any], None] | None = None,
    cloud_bridge: bool = False,
) -> str:
    """Return the host id a create with ``required_capabilities`` lands on.

    With *host_id*, the caller must own that host (404/403 first, so another
    user's host never reveals what it has), offer every tag and be below its
    ``max_load`` and ``max_running_sessions`` and be online; a ``placement: manual`` host
    qualifies when named.
    Without it, the owned host that is online, ``placement: auto``, a real machine (not a
    server-managed sandbox), below its ``max_load`` and offers every tag with the lowest
    reported 1-minute load wins; a host that reported no load ranks after every
    host that did, then by host id. A miss never falls back to another host.

    :param required_capabilities: Tags the host must offer, e.g. ``["os:macos"]``.
    :param host_id: The host the caller named, or ``None`` to pick one.
    :param user_id: Authenticated caller, or ``None`` when auth is disabled (the
        reserved ``"local"`` owner).
    :param host_store: Persistent host registrations.
    :param host_registry: Live host tunnels on this replica.
    :param machine_access: The machine principal's grant, for a named host.
    :param host_check: Policy a picked host must pass, raising to refuse it (e.g. the
        orchestration-host allowlist). A picked host that fails it is skipped for the next
        candidate; when every candidate fails, the first refusal is raised as is, not a 422.
        A named host is not checked here.
    :param cloud_bridge: The session is a cloud bridge, which ``max_running_sessions``
        does not limit.
    :returns: The chosen host id.
    :raises HTTPException: 404/403 for a named host the caller may not use; 422
        naming the unmatched tags when no host qualifies.
    """
    from omnigent.server.routes._host_launch import resolve_host_owner

    if host_store is None or host_registry is None:
        raise HTTPException(
            status_code=422,
            detail="required_capabilities needs a server with connected hosts",
        )
    needed = ", ".join(required_capabilities)
    if host_id is not None:
        host = await asyncio.to_thread(
            resolve_host_owner,
            user_id=user_id,
            host_id=host_id,
            host_store=host_store,
            machine_access=machine_access,
        )
        missing = missing_needs(
            required_capabilities, host_registry.host_capabilities(host.host_id)
        )
        if missing:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"host {host.name or host.host_id!r} lacks required capabilities: "
                    f"{', '.join(missing)}"
                ),
            )
        if not host_is_live(host):
            raise HTTPException(
                status_code=422,
                detail=f"host {host.name or host.host_id!r} is offline and offers: {needed}",
            )
        refusal_reason = await asyncio.to_thread(
            _capacity_refusal_for,
            host,
            host_registry.get(host.host_id),
            host_registry,
            conversation_store,
            cloud_bridge,
        )
        if refusal_reason is not None:
            raise HTTPException(
                status_code=422,
                detail=f"{refusal_reason} and offers: {needed}",
            )
        return host_id

    owner = user_id if user_id is not None else "local"
    hosts = await asyncio.to_thread(host_store.list_hosts, owner)
    candidates: list[tuple[int, float, str, Any]] = []
    offering = 0
    for host in hosts:
        if host.sandbox_provider is not None or not host_is_live(host):
            continue
        conn = host_registry.get(host.host_id)
        if conn is None:
            continue
        if missing_needs(required_capabilities, host_registry.host_capabilities(host.host_id)):
            continue
        offering += 1
        placement = host_registry.host_placement(host.host_id)
        if placement.placement != "auto":
            continue
        load = _host_load(conn)
        refusal_reason = await asyncio.to_thread(
            _capacity_refusal_for, host, conn, host_registry, conversation_store, cloud_bridge
        )
        if refusal_reason is not None:
            continue
        candidates.append((0 if load is not None else 1, load or 0.0, host.host_id, host))
    if not candidates:
        reason = (
            "every host offering them is manual or at its max_load or max_running_sessions"
            if offering
            else "no online host you own offers them"
        )
        raise HTTPException(
            status_code=422,
            detail=(
                f"no eligible host offers required capabilities: {needed} ({reason}); "
                "name a host with host_id or free one up"
            ),
        )
    candidates.sort(key=lambda c: c[:3])
    refusal: Exception | None = None
    for *_rank, picked_id, picked in candidates:
        if host_check is not None:
            try:
                await asyncio.to_thread(host_check, picked)
            except Exception as exc:  # noqa: BLE001 - the policy's own refusal, re-raised below
                refusal = refusal or exc
                continue
        return picked_id
    assert refusal is not None
    raise refusal
