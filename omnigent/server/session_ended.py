"""Tell the runner that an archived or deleted session ended, so its agent can end what it holds.

A ``claude-cloud`` session keeps a claude.ai cloud session that outlives its runner. Only the
bridge on the runner host holds the claude.ai login, so the server sends the runner a
``session_ended`` event and the bridge archives its cloud session. A runner that left idle is
started again to hear it. When the remote session cannot be stopped (host offline, bridge or
API error), close/archive reports a failure naming the remote session instead of silently
succeeding.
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
from omnigent.errors import ErrorCode, OmnigentError, WrongReplicaError
from omnigent.harness_aliases import canonicalize_harness
from omnigent.server.machine_access import CLOUD_SESSION_HARNESS, spec_harness_id
from omnigent.server.runner_wake import RUNNER_NEVER_RAN_IT, RunnerWaker

_logger = logging.getLogger(__name__)

SESSION_ENDED_EVENT_TYPE = "session_ended"
# Above the runner's own forward bound, which is above the bridge's archive call.
_SESSION_ENDED_TIMEOUT_S = 65.0

_CLOUD_SESSION_ID_RE = re.compile(r"^(?:session|cse)_[A-Za-z0-9]{10,}$")
_CLOUD_SESSION_URL_RE = re.compile(r"https://claude\.ai/code/((?:session|cse)_[A-Za-z0-9]{10,})")
_CLOUD_SESSION_SCAN_LIMIT = 50

# Session → the remote stop in flight. Starting a runner takes seconds, in which a second
# archive or delete of the session must not end its cloud session again.
# custom-lint: disable-next=workspace-scoped-cache -- keys are globally unique session ids
_stops_in_flight: dict[str, asyncio.Task[SessionEndedResult]] = {}


@dataclass(frozen=True)
class SessionEndedResult:
    """Outcome of asking a session's runner to end external state (e.g. a claude.ai session)."""

    delivered: bool
    required: bool
    remote_session_id: str | None = None
    error: str | None = None


def format_remote_session_label(remote_session_id: str | None) -> str:
    """Human-readable label naming the remote claude.ai cloud session when known."""
    if remote_session_id:
        return f"claude.ai cloud session {remote_session_id} (https://claude.ai/code/{remote_session_id})"
    return "claude.ai cloud session"


def is_claude_cloud_session(
    conv: Conversation, harness: str | None, *, agent_store: Any = None
) -> bool:
    """
    Whether *conv* runs on the claude-cloud bridge, whose cloud session outlives it.

    :param conv: The session row.
    :param harness: Its resolved harness, which reads ``acp`` for any ACP agent named by
        the agent's spec; the spec then tells which one it is.
    :param agent_store: Store for the session's agent, or ``None`` for the global one.
    :returns: ``False`` too when the spec cannot be read.
    """
    if harness == CLOUD_SESSION_HARNESS:
        return True
    if harness != "acp" or conv.harness_override or conv.agent_id is None:
        return False
    from omnigent.runtime import get_agent_cache
    from omnigent.runtime._globals import _agent_store
    from omnigent.runtime.workflow import _find_spec_by_name

    try:
        store = agent_store or _agent_store
        agent = store.get(conv.agent_id) if store is not None else None
        if agent is None:
            return False
        spec = get_agent_cache().load_spec(
            agent.id, agent.bundle_location, expand_env=agent.operator_authored
        )
        if conv.sub_agent_name:
            spec = _find_spec_by_name(spec, conv.sub_agent_name) or spec
        return spec_harness_id(spec) == CLOUD_SESSION_HARNESS
    except Exception:
        _logger.warning(
            "Could not read the agent spec of %s; not treating it as a cloud session",
            conv.id,
            exc_info=True,
            extra={"session_id": conv.id},
        )
        return False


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
    conv: Conversation, conversation_store: Any | None
) -> tuple[str | None, bool]:
    """Return ``(remote_session_id, has_items)`` for *conv*."""
    ext = getattr(conv, "external_session_id", None)
    remote_id = ext if isinstance(ext, str) and _CLOUD_SESSION_ID_RE.fullmatch(ext) else None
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
        for text in _extract_text_fragments(getattr(item, "data", None)):
            for match in _CLOUD_SESSION_URL_RE.finditer(text):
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


async def end_remote_session(
    conv: Conversation,
    *,
    runner_router: Any = None,
    agent_store: Any = None,
    conversation_store: Any = None,
    waker: RunnerWaker | None = None,
) -> SessionEndedResult:
    """Post ``session_ended`` to the runner of *conv* and report whether the remote stop succeeded.

    Only an ACP-harness session is told. For ``acp:claude-cloud`` sessions that have a remote
    cloud session (or have started turns), a missing runner or failed stop returns
    ``required=True`` with an ``error`` naming the remote session so close/archive callers can
    refuse to report success. With a *waker*, a session that must be stopped and has no
    runner gets one started first.
    """
    from omnigent.server.routes._sessions.common import get_server_runner_router
    from omnigent.server.routes._sessions.helpers import _get_runner_client, _resolve_harness

    try:
        harness = _resolve_harness(conv, agent_store=agent_store)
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

    is_claude_cloud = await asyncio.to_thread(
        is_claude_cloud_session, conv, harness, agent_store=agent_store
    )
    remote_session_id: str | None = None
    has_items = False
    if is_claude_cloud:
        remote_session_id, has_items = await asyncio.to_thread(
            _inspect_cloud_transcript, conv, conversation_store
        )
    requires_remote_stop = is_claude_cloud and (remote_session_id is not None or has_items)
    remote_label = format_remote_session_label(remote_session_id)

    try:
        client = await _get_runner_client(
            conv.id, runner_router or get_server_runner_router(), conversation=conv
        )
        if client is None and requires_remote_stop and waker is not None:
            client, conv = await waker.wake(conv)
            waker = None
    except WrongReplicaError:
        raise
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

    async def tell(runner: httpx.AsyncClient) -> httpx.Response:
        return await runner.post(
            f"/v1/sessions/{conv.id}/events",
            json=payload,
            timeout=_SESSION_ENDED_TIMEOUT_S,
        )

    try:
        try:
            resp = await tell(client)
        except RUNNER_NEVER_RAN_IT:
            # It left as the notice arrived.
            woken = None
            if requires_remote_stop and waker is not None:
                woken, _ = await waker.wake(conv)
            if woken is None:
                raise
            resp = await tell(woken)
    except WrongReplicaError:
        raise
    except (httpx.HTTPError, ConnectionError, OSError) as exc:
        _logger.warning(
            "Could not tell the runner that session %s ended",
            conv.id,
            exc_info=True,
            extra={"session_id": conv.id},
        )
        if is_claude_cloud:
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
        if is_claude_cloud:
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
        if is_claude_cloud:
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
        required=is_claude_cloud,
        remote_session_id=remote_session_id,
        error=None,
    )


async def stop_remote_session_or_raise(
    conv: Conversation,
    *,
    runner_router: Any = None,
    agent_store: Any = None,
    conversation_store: Any = None,
    waker: RunnerWaker | None = None,
) -> bool:
    """Stop any remote cloud session for *conv*, raising :class:`OmnigentError` on failure.

    A call for a session already being stopped joins that stop. With a *waker*, a runner
    that left is started again to stop it.

    Returns ``True`` when a ``session_ended`` notice was delivered to the runner.
    """
    stop = _stops_in_flight.get(conv.id)
    if stop is None:
        stop = asyncio.create_task(
            end_remote_session(
                conv,
                runner_router=runner_router,
                agent_store=agent_store,
                conversation_store=conversation_store,
                waker=waker,
            ),
            name=f"stop-remote-session:{conv.id}",
        )
        _stops_in_flight[conv.id] = stop
        stop.add_done_callback(lambda _done: _stops_in_flight.pop(conv.id, None))
    # Shielded: a caller that goes away must not cut the stop another one joined.
    result = await asyncio.shield(stop)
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
    waker: RunnerWaker | None = None,
) -> bool:
    """
    Post ``session_ended`` to the runner of *conv*; ``False`` when nothing was delivered.

    Only an ACP-harness session is told. No runner, or a failed post, is logged and the
    caller's own archive proceeds either way.

    :param conv: The archived Omnigent session.
    :param runner_router: The server's runner router, or ``None`` for the global one.
    :param agent_store: Store for resolving the session's harness, or ``None`` for the global one.
    :param conversation_store: Optional conversation store for extracting a cloud session id.
    :param waker: Starts the runner of a claude-cloud session that has none, or ``None``.
    :returns: Whether the runner accepted the event.
    """
    result = await end_remote_session(
        conv,
        runner_router=runner_router,
        agent_store=agent_store,
        conversation_store=conversation_store,
        waker=waker,
    )
    return result.delivered
