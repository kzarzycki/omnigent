"""Resolve a host's configured default agent to a launchable agent id."""

from __future__ import annotations

import asyncio
import logging

from omnigent.db.utils import builtin_agent_id
from omnigent.native.native_coding_agents import (
    NATIVE_CODING_AGENTS,
    native_coding_agent_for_harness,
)
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.machine_access import spec_harness_id
from omnigent.stores import AgentStore
from omnigent.stores.host_store import Host, HostStore
from omnigent.util.uuid import InvalidUuidError, uuid_to_bytes

_logger = logging.getLogger(__name__)


def _agent_harness(
    *,
    agent: object,
    native_harness: str | None,
    agent_cache: AgentCache | None,
) -> str | None:
    """Return the harness identifier for *agent*, or ``None`` if unknown."""
    if native_harness is not None:
        return native_harness
    agent_id = getattr(agent, "id", None)
    bundle_location = getattr(agent, "bundle_location", None)
    if agent_cache is None or not agent_id or not bundle_location:
        return None
    try:
        spec = agent_cache.load_spec(agent_id, bundle_location)
        return spec_harness_id(spec)
    except Exception:  # noqa: BLE001 — unreadable bundle must not crash defaulting
        return None


def _is_harness_ready_on_host(host: Host, harness: str | None) -> bool:
    """Whether *harness* is ready on *host* according to its last readiness report.

    Missing readiness metadata (older host or harness not in the native probe
    map, such as a custom ACP bridge) is treated as ready so launch-time checks
    remain authoritative.
    """
    if harness is None or host.configured_harnesses is None:
        return True
    if harness not in host.configured_harnesses:
        return True
    return host.configured_harnesses[harness] is True


async def resolve_host_default_agent_id(
    *,
    host_store: HostStore | None,
    host_id: str | None,
    user_id: str | None,
    agent_store: AgentStore,
    agent_cache: AgentCache | None = None,
) -> str | None:
    """Resolve *host_id*'s ``default_agent`` to an available ``agent_id``.

    Accepts a native agent key (e.g. ``"claude"``), a harness spelling
    (e.g. ``"claude-native"``), a registered agent name (e.g. ``"claude-cloud"``),
    or an existing ``agent_id``. Returns ``None`` when the host has no default
    agent, is not owned by *user_id*, the agent does not exist, or the host
    explicitly reports the agent's harness as not ready.
    """
    if host_store is None or not host_id:
        return None
    host = await asyncio.to_thread(host_store.get_host, host_id)
    if host is None:
        return None
    if user_id is not None and host.user_id != user_id:
        return None
    raw = host.default_agent.strip() if isinstance(host.default_agent, str) else ""
    if not raw:
        return None

    by_key = {native.key: native for native in NATIVE_CODING_AGENTS}
    native = by_key.get(raw) or native_coding_agent_for_harness(raw)
    agent = None
    if native is not None:
        agent = await asyncio.to_thread(agent_store.get, builtin_agent_id(native.agent_name))
        if agent is None:
            agent = await asyncio.to_thread(agent_store.get_by_name, native.agent_name)
    if agent is None:
        try:
            uuid_to_bytes(raw)
        except InvalidUuidError:
            pass
        else:
            agent = await asyncio.to_thread(agent_store.get, raw)
    if agent is None:
        agent = await asyncio.to_thread(agent_store.get_by_name, raw)
    if agent is None:
        _logger.debug("Host %s default_agent %r did not match any registered agent", host_id, raw)
        return None

    harness = _agent_harness(
        agent=agent,
        native_harness=native.harness if native is not None else None,
        agent_cache=agent_cache,
    )
    if not _is_harness_ready_on_host(host, harness):
        _logger.debug(
            "Host %s default_agent %r (harness=%r) is not ready on host",
            host_id,
            raw,
            harness,
        )
        return None
    return agent.id
