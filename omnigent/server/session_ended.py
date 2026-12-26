"""Tell the runner that an archived or deleted session ended, so its agent can end what it holds.

A cloud session (``claude-cloud``, ``agy-cloud``) keeps a remote session that outlives its runner.
Only the bridge on the runner host holds that login, so the server sends the runner a
``session_ended`` event and the bridge archives or deletes its remote session. When that session
cannot be stopped (runner offline, bridge or API error), close/archive reports a failure
naming it instead of silently succeeding.
A cancel or a runner restart sends nothing: that cloud session must keep running.
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from typing import Any

import httpx

from omnigent.entities.conversation import Conversation
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.harness_aliases import canonicalize_harness
from omnigent.runner.transports.ws_tunnel.transport import RunnerClosedIdleError
from omnigent.server import session_revival
from omnigent.server.machine_access import (
    CLOUD_SESSION_HARNESS,
    is_cloud_session_harness,
    spec_harness_id,
)

_logger = logging.getLogger(__name__)

SESSION_ENDED_EVENT_TYPE = "session_ended"
# Above the runner's own forward bound, which is above the bridge's archive call.
_SESSION_ENDED_TIMEOUT_S = 65.0

_CLOUD_SESSION_ID_RE = re.compile(r"^(?:session|cse)_[A-Za-z0-9]{10,}$")
_CLOUD_SESSION_URL_RE = re.compile(r"https://claude\.ai/code/((?:session|cse)_[A-Za-z0-9]{10,})")
_CLOUD_SESSION_SCAN_LIMIT = 50
# The agy bridge's announcement. Its match deletes a conversation, so it counts only where the
# bridge writes it: at the start of an assistant message, never where a brief quotes one.
_AGY_SESSION_MARKER_RE = re.compile(r"cloud session: antigravity-remote://(\S+)")


@dataclass(frozen=True)
class SessionEndedResult:
    """Outcome of asking a session's runner to end external state (e.g. a claude.ai session)."""

    delivered: bool
    required: bool
    remote_session_id: str | None = None
    error: str | None = None


def format_remote_session_label(
    remote_session_id: str | None, harness: str | None = CLOUD_SESSION_HARNESS
) -> str:
    """Human-readable label naming the remote cloud session when known."""
    if harness != CLOUD_SESSION_HARNESS:
        name = "Antigravity cloud session"
        return f"{name} {remote_session_id}" if remote_session_id else name
    if remote_session_id:
        return f"claude.ai cloud session {remote_session_id} (https://claude.ai/code/{remote_session_id})"
    return "claude.ai cloud session"


def _extract_text_fragments(data: Any) -> list[str]:
    """Pull text strings from a ConversationItem's data payload."""
    fragments: list[str] = []
    if data is None:
        return fragments
    for attr in ("content", "summary"):
        value = getattr(data, attr, None)
        if isinstance(value, str):
            fragments.append(value)
        elif isinstance(value, list):
            for part in value:
                if isinstance(part, str):
                    fragments.append(part)
                elif isinstance(part, dict):
                    text = part.get("text")
                    if isinstance(text, str):
                        fragments.append(text)
                else:
                    text = getattr(part, "text", None)
                    if isinstance(text, str):
                        fragments.append(text)
    text = getattr(data, "text", None)
    if isinstance(text, str):
        fragments.append(text)
    return fragments


def _inspect_cloud_transcript(
    conv: Conversation, conversation_store: Any | None, harness: str
) -> tuple[str | None, bool]:
    """Return ``(remote_session_id, has_items)`` for *conv*."""
    is_claude = harness == CLOUD_SESSION_HARNESS
    ext = getattr(conv, "external_session_id", None)
    remote_id = (
        ext if is_claude and isinstance(ext, str) and _CLOUD_SESSION_ID_RE.fullmatch(ext) else None
    )
    if conversation_store is None or not hasattr(conversation_store, "list_items"):
        return remote_id, remote_id is not None
    try:
        page = conversation_store.list_items(conv.id, limit=_CLOUD_SESSION_SCAN_LIMIT, order="asc")
    except Exception:
        _logger.debug("Could not scan items of %s for cloud session id", conv.id, exc_info=True)
        return remote_id, remote_id is not None
    items = getattr(page, "data", None) or []
    has_items = bool(items)
    for item in items:
        data = getattr(item, "data", None)
        for text in _extract_text_fragments(data):
            if is_claude:
                for match in _CLOUD_SESSION_URL_RE.finditer(text):
                    remote_id = match.group(1)
            elif getattr(data, "role", None) == "assistant":
                if match := _AGY_SESSION_MARKER_RE.match(text):
                    remote_id = match.group(1)
    return remote_id, has_items


def _response_error_detail(resp: httpx.Response) -> str:
    try:
        payload = resp.json()
    except ValueError:
        payload = None
    if isinstance(payload, dict):
        err = payload.get("error")
        if isinstance(err, dict) and isinstance(err.get("message"), str) and err["message"]:
            return err["message"]
        detail = payload.get("detail")
        if isinstance(detail, str) and detail:
            return detail
    text = resp.text.strip() if isinstance(resp.text, str) else ""
    return text or f"runner returned status {resp.status_code}"


def resolve_ended_harness(conv: Conversation, *, agent_store: Any = None) -> str | None:
    """The session's harness, keeping the ``acp:<slug>`` that names a cloud agent.

    The canonical id of a spec-declared ``acp:claude-cloud`` agent is plain ``acp``.
    """
    from omnigent.runtime import get_agent_cache
    from omnigent.runtime.workflow import _find_spec_by_name
    from omnigent.server.routes._sessions.helpers import _resolve_harness

    harness = _resolve_harness(conv, agent_store=agent_store)
    if harness != "acp":
        return harness
    try:
        if agent_store is None:
            from omnigent.runtime._globals import _agent_store as agent_store
        agent = agent_store.get(conv.agent_id)
        spec = get_agent_cache().load_spec(
            agent.id, agent.bundle_location, expand_env=agent.operator_authored
        )
        if conv.sub_agent_name:
            spec = _find_spec_by_name(spec, conv.sub_agent_name) or spec
        return spec_harness_id(spec)
    except Exception:
        _logger.warning("Could not read the harness of %s from its spec", conv.id, exc_info=True)
        return harness


# Endings in flight, so calls that overlap (two archives while a runner starts) tell it once.
# custom-lint: disable-next=workspace-scoped-cache -- keys are globally unique session ids
_ending: dict[str, asyncio.Task[SessionEndedResult]] = {}


async def end_remote_session(
    conv: Conversation,
    *,
    runner_router: Any = None,
    agent_store: Any = None,
    conversation_store: Any = None,
    app_state: Any = None,
) -> SessionEndedResult:
    """:func:`_end_remote_session`, joining a call already running for this session."""
    task = _ending.get(conv.id)
    if task is None:
        task = _ending[conv.id] = asyncio.create_task(
            _end_remote_session(
                conv,
                runner_router=runner_router,
                agent_store=agent_store,
                conversation_store=conversation_store,
                app_state=app_state,
            )
        )
        task.add_done_callback(lambda _done: _ending.pop(conv.id, None))
    # A caller that gives up must not cancel the ending the others wait on.
    return await asyncio.shield(task)


async def _end_remote_session(
    conv: Conversation,
    *,
    runner_router: Any,
    agent_store: Any,
    conversation_store: Any,
    app_state: Any,
) -> SessionEndedResult:
    """Post ``session_ended`` to the runner of *conv* and report whether the remote stop succeeded.

    Only an ACP-harness session is told. For cloud-harness sessions that have a remote
    cloud session (or have started turns), a missing runner or failed stop returns
    ``required=True`` with an ``error`` naming the remote session so close/archive callers can
    refuse to report success. With ``app_state``, a runner that has exited is started again
    first, as long as its host is online.
    """
    from omnigent.server.routes._sessions.common import get_server_runner_router
    from omnigent.server.routes._sessions.helpers import _get_runner_client

    try:
        harness = await asyncio.to_thread(resolve_ended_harness, conv, agent_store=agent_store)
    except Exception:
        _logger.warning(
            "Session-ended harness lookup failed for %s",
            conv.id,
            exc_info=True,
            extra={"session_id": conv.id},
        )
        return SessionEndedResult(delivered=False, required=False)

    if harness is None:
        _logger.warning(
            "Session %s ended but its harness could not be resolved; no notice sent",
            conv.id,
            extra={"session_id": conv.id},
        )
        return SessionEndedResult(delivered=False, required=False)

    if canonicalize_harness(harness) != "acp":
        return SessionEndedResult(delivered=False, required=False)

    is_cloud = is_cloud_session_harness(harness)
    remote_session_id: str | None = None
    has_items = False
    if is_cloud:
        remote_session_id, has_items = await asyncio.to_thread(
            _inspect_cloud_transcript, conv, conversation_store, harness
        )
    # In-process sub-agents have transcript items without owning a remote cloud session.
    is_child = getattr(conv, "kind", None) == "sub_agent" or (
        getattr(conv, "parent_conversation_id", None) is not None
    )
    requires_remote_stop = is_cloud and (
        remote_session_id is not None or (has_items and not is_child)
    )
    remote_label = format_remote_session_label(remote_session_id, harness)

    try:
        client = await _get_runner_client(
            conv.id, runner_router or get_server_runner_router(), conversation=conv
        )
    except (httpx.HTTPError, ConnectionError, OSError) as exc:
        _logger.warning(
            "Could not reach runner for session %s (%s)",
            conv.id,
            remote_label,
            exc_info=True,
            extra={"session_id": conv.id},
        )
        if requires_remote_stop:
            return SessionEndedResult(
                delivered=False,
                required=True,
                remote_session_id=remote_session_id,
                error=(
                    f"Could not stop {remote_label}: runner is unreachable ({exc}); "
                    "the remote session may still be running"
                ),
            )
        return SessionEndedResult(
            delivered=False, required=False, remote_session_id=remote_session_id
        )
    except Exception as exc:
        _logger.warning(
            "Session-ended runner lookup failed for %s",
            conv.id,
            exc_info=True,
            extra={"session_id": conv.id},
        )
        if requires_remote_stop:
            return SessionEndedResult(
                delivered=False,
                required=True,
                remote_session_id=remote_session_id,
                error=(
                    f"Could not stop {remote_label}: {exc}; "
                    "the remote session may still be running"
                ),
            )
        return SessionEndedResult(
            delivered=False, required=False, remote_session_id=remote_session_id
        )

    if client is None and requires_remote_stop and app_state is not None:
        woken = await wake_runner(
            conv,
            app_state=app_state,
            runner_router=runner_router or get_server_runner_router(),
            conversation_store=conversation_store,
        )
        client = woken[0] if woken is not None else None

    if client is None:
        _logger.warning(
            "Session %s ended with no runner to tell; its cloud session (%s) stays active",
            conv.id,
            remote_session_id or "unknown",
            extra={"session_id": conv.id},
        )
        if requires_remote_stop:
            return SessionEndedResult(
                delivered=False,
                required=True,
                remote_session_id=remote_session_id,
                error=(
                    f"Could not stop {remote_label}: bridge runner is offline; "
                    "the remote session may still be running"
                ),
            )
        return SessionEndedResult(
            delivered=False, required=False, remote_session_id=remote_session_id
        )

    payload: dict[str, Any] = {"type": SESSION_ENDED_EVENT_TYPE}
    if remote_session_id is not None:
        payload["remote_session_id"] = remote_session_id
    if requires_remote_stop:
        # The id may not be found yet; the runner must still fail loud if the stop fails.
        payload["require_stop"] = True

    try:
        try:
            resp = await client.post(
                f"/v1/sessions/{conv.id}/events",
                json=payload,
                timeout=_SESSION_ENDED_TIMEOUT_S,
            )
        except RunnerClosedIdleError:
            # The runner was exiting and took nothing: start one and tell it once.
            async with session_revival.relaunched_after_idle_exit(
                conv, conversation_store
            ) as woken:
                if woken is None:
                    raise
                resp = await woken[0].post(
                    f"/v1/sessions/{conv.id}/events",
                    json=payload,
                    timeout=_SESSION_ENDED_TIMEOUT_S,
                )
    except (httpx.HTTPError, ConnectionError, OSError) as exc:
        _logger.warning(
            "Could not tell the runner that session %s ended",
            conv.id,
            exc_info=True,
            extra={"session_id": conv.id},
        )
        if is_cloud:
            return SessionEndedResult(
                delivered=False,
                required=True,
                remote_session_id=remote_session_id,
                error=(
                    f"Could not stop {remote_label}: failed to contact runner ({exc}); "
                    "the remote session may still be running"
                ),
            )
        return SessionEndedResult(
            delivered=False, required=False, remote_session_id=remote_session_id
        )
    except Exception as exc:
        _logger.warning(
            "Session-ended notice failed for %s",
            conv.id,
            exc_info=True,
            extra={"session_id": conv.id},
        )
        if is_cloud:
            return SessionEndedResult(
                delivered=False,
                required=True,
                remote_session_id=remote_session_id,
                error=(
                    f"Could not stop {remote_label}: {exc}; "
                    "the remote session may still be running"
                ),
            )
        return SessionEndedResult(
            delivered=False, required=False, remote_session_id=remote_session_id
        )

    if resp.status_code >= 400:
        detail = _response_error_detail(resp)
        _logger.warning(
            "Runner refused the session-ended notice for %s (status %s): %s",
            conv.id,
            resp.status_code,
            detail,
            extra={"session_id": conv.id},
        )
        if is_cloud:
            needs_label = bool(remote_session_id and remote_session_id not in detail) or (
                "claude.ai" not in detail and "session_" not in detail and "cse_" not in detail
            )
            if needs_label:
                message = f"Could not stop {remote_label}: {detail}"
            else:
                message = f"Could not stop remote session: {detail}"
            return SessionEndedResult(
                delivered=False,
                required=True,
                remote_session_id=remote_session_id,
                error=message,
            )
        return SessionEndedResult(
            delivered=False, required=False, remote_session_id=remote_session_id
        )

    return SessionEndedResult(
        delivered=True,
        required=is_cloud,
        remote_session_id=remote_session_id,
        error=None,
    )


async def wake_runner(
    conv: Conversation, *, app_state: Any, runner_router: Any, conversation_store: Any
) -> tuple[httpx.AsyncClient, Conversation] | None:
    """Start the session's runner again, as ``/compact`` does; ``None`` if it can't be."""
    from omnigent.runner.routing import routing_host_session
    from omnigent.server.routes.sessions import (
        _ensure_runner_session_initialized,
        ensure_runner_connected,
    )

    try:
        owner = (
            await asyncio.to_thread(routing_host_session, conv, conversation_store)
            if conv.host_id is None and conversation_store is not None
            else conv
        )
        if owner is None:
            return None
        client, woken_owner = await ensure_runner_connected(
            session_id=owner.id,
            conv=owner,
            app_state=app_state,
            conversation_store=conversation_store,
            runner_router=runner_router,
        )
        if client is not None:
            target = woken_owner if owner.id == conv.id else conv
            # A new runner needs the session's spec before it can start a worker.
            await _ensure_runner_session_initialized(
                target.id,
                target,
                client,
                conversation_store,
                initializer=getattr(app_state, "runner_session_initializer", None),
                suppress_recovery_turn=True,
                trigger="native_control",
            )
            return client, target
    except Exception:
        _logger.warning(
            "Could not wake a runner for session %s",
            conv.id,
            exc_info=True,
            extra={"session_id": conv.id},
        )
        return None
    return None


async def stop_remote_session_or_raise(
    conv: Conversation,
    *,
    runner_router: Any = None,
    agent_store: Any = None,
    conversation_store: Any = None,
    app_state: Any = None,
) -> bool:
    """Stop any remote cloud session for *conv*, raising :class:`OmnigentError` on failure.

    Returns ``True`` when a ``session_ended`` notice was delivered to the runner.
    """
    result = await end_remote_session(
        conv,
        runner_router=runner_router,
        agent_store=agent_store,
        conversation_store=conversation_store,
        app_state=app_state,
    )
    if result.required and not result.delivered:
        raise OmnigentError(
            result.error
            or f"Could not stop {format_remote_session_label(result.remote_session_id)}",
            code=ErrorCode.RUNNER_UNAVAILABLE,
        )
    return result.delivered


async def notify_session_ended(
    conv: Conversation,
    *,
    runner_router: Any = None,
    agent_store: Any = None,
    conversation_store: Any = None,
) -> bool:
    """
    Post ``session_ended`` to the runner of *conv*; ``False`` when nothing was delivered.

    Only an ACP-harness session is told. No runner, or a failed post, is logged and the
    caller's own archive proceeds either way.

    :param conv: The archived Omnigent session.
    :param runner_router: The server's runner router, or ``None`` for the global one.
    :param agent_store: Store for resolving the session's harness, or ``None`` for the global one.
    :param conversation_store: Optional conversation store for extracting a cloud session id.
    :returns: Whether the runner accepted the event.
    """
    result = await end_remote_session(
        conv,
        runner_router=runner_router,
        agent_store=agent_store,
        conversation_store=conversation_store,
    )
    return result.delivered
