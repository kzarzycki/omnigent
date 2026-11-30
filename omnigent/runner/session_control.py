"""Runner handlers for sys_session_stop and opt-in sys_session_resolve_elicitation."""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import quote

import httpx

from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.session_host import normalize_session_id
from omnigent.tools.builtins.ask_user_question import QUESTION_ID_PREFIX

_VALID_STOP_MODES = frozenset({"interrupt", "stop"})
_VALID_ELICITATION_ACTIONS = frozenset({"accept", "decline", "cancel"})


def _extract_error_detail(response: httpx.Response) -> tuple[str | None, str | None]:
    """Extract ``(error_code, message)`` from a structured server JSON error response."""
    try:
        payload = response.json()
    except ValueError:
        return None, None
    if not isinstance(payload, dict):
        return None, None
    err = payload.get("error")
    if isinstance(err, dict):
        code = err.get("code")
        message = err.get("message")
        return (
            code if isinstance(code, str) else None,
            message if isinstance(message, str) else None,
        )
    return None, None


def _error_payload(prefix: str, response: httpx.Response) -> str:
    """Build a JSON tool-error string preserving structured server error codes."""
    error_code, error_message = _extract_error_detail(response)
    payload: dict[str, Any] = {
        "error": error_message or f"{prefix} returned {response.status_code}",
        "detail": response.text[:1000],
    }
    if error_code is not None:
        payload["error_code"] = error_code
    return json.dumps(payload)


async def execute_session_stop(
    args: dict[str, Any],
    client: httpx.AsyncClient | None,
    source_id: str | None,
) -> str:
    """Interrupt or stop an owned peer or child session via the server events API."""
    try:
        target = normalize_session_id(args.get("session_id"))
    except ValueError:
        return json.dumps({"error": "Provide a valid session_id (UUID or numeric managed ID)"})
    mode = args.get("mode", "interrupt")
    if not isinstance(mode, str) or mode not in _VALID_STOP_MODES:
        return json.dumps({"error": "mode must be 'interrupt' or 'stop'"})
    if client is None or source_id is None:
        return json.dumps({"error": "sys_session_stop requires an authenticated runner"})

    path = f"/v1/sessions/{target}/events"
    headers = {ORCHESTRATION_SOURCE_HEADER: source_id}

    async def _post_event(event_type: str) -> httpx.Response | None:
        return await client.post(
            path,
            headers=headers,
            json={"type": event_type, "data": {}},
            timeout=60.0,
        )

    if mode == "stop":
        try:
            response = await _post_event("stop_session")
        except (httpx.HTTPError, ValueError) as exc:
            return json.dumps({"error": f"sys_session_stop failed: {exc}"})
        assert response is not None
        if response.is_error:
            return _error_payload("sys_session_stop", response)
        return json.dumps(
            {"session_id": target, "mode": "stop", "stopped": True, "status": "stopped"}
        )

    try:
        response = await _post_event("interrupt")
    except (httpx.HTTPError, ValueError) as exc:
        return json.dumps({"error": f"sys_session_stop failed: {exc}"})
    assert response is not None

    needs_stop_fallback = False
    if response.is_error:
        error_code, _ = _extract_error_detail(response)
        if response.status_code == 503 and error_code == "runner_unavailable":
            needs_stop_fallback = True
        else:
            return _error_payload("sys_session_stop", response)
    else:
        try:
            ack = response.json()
        except ValueError:
            ack = {}
        if isinstance(ack, dict) and ack.get("delivered") is False:
            needs_stop_fallback = True

    if needs_stop_fallback:
        try:
            fallback_response = await _post_event("stop_session")
        except (httpx.HTTPError, ValueError) as exc:
            return json.dumps({"error": f"sys_session_stop fallback failed: {exc}"})
        assert fallback_response is not None
        if fallback_response.is_error:
            return _error_payload("sys_session_stop", fallback_response)
        return json.dumps(
            {"session_id": target, "mode": "stop", "stopped": True, "status": "stopped"}
        )

    return json.dumps(
        {"session_id": target, "mode": "interrupt", "stopped": True, "status": "interrupted"}
    )


async def execute_session_resolve_elicitation(
    args: dict[str, Any],
    client: httpx.AsyncClient | None,
    source_id: str | None,
    *,
    agent_spec: Any = None,
) -> str:
    """Resolve a pending non-question elicitation on another owned session (opt-in only)."""
    if getattr(agent_spec, "agent_elicitation_resolution", False) is not True:
        return json.dumps(
            {
                "error": (
                    "sys_session_resolve_elicitation is not enabled for this agent "
                    "(set agent_elicitation_resolution: true in the spec)"
                )
            }
        )
    try:
        target = normalize_session_id(args.get("session_id"))
    except ValueError:
        return json.dumps({"error": "Provide a valid session_id (UUID or numeric managed ID)"})
    raw_elicitation_id = args.get("elicitation_id")
    if not isinstance(raw_elicitation_id, str) or not raw_elicitation_id.strip():
        return json.dumps({"error": "sys_session_resolve_elicitation requires 'elicitation_id'"})
    elicitation_id = raw_elicitation_id.strip()
    if elicitation_id.startswith(QUESTION_ID_PREFIX):
        return json.dumps(
            {
                "error": (
                    "Use sys_resolve_question to resolve question cards; "
                    "sys_session_resolve_elicitation refuses question_* IDs"
                )
            }
        )
    action = args.get("action")
    if not isinstance(action, str) or action not in _VALID_ELICITATION_ACTIONS:
        return json.dumps({"error": "action must be 'accept', 'decline', or 'cancel'"})
    content = args.get("content")
    if content is not None and not isinstance(content, dict):
        return json.dumps({"error": "content must be an object when provided"})
    if client is None or source_id is None:
        return json.dumps(
            {"error": "sys_session_resolve_elicitation requires an authenticated runner"}
        )
    try:
        normalized_source = normalize_session_id(source_id)
    except ValueError:
        normalized_source = source_id.strip()
    if normalized_source == target:
        return json.dumps({"error": "A session cannot resolve its own elicitation"})

    body: dict[str, Any] = {"session_id": target, "action": action}
    if content is not None:
        body["content"] = content
    encoded_source = quote(source_id.strip(), safe="")
    encoded_elicitation = quote(elicitation_id, safe="")
    try:
        response = await client.post(
            f"/v1/sessions/{encoded_source}/elicitations/{encoded_elicitation}/resolve",
            headers={ORCHESTRATION_SOURCE_HEADER: source_id},
            json=body,
            timeout=30.0,
        )
    except (httpx.HTTPError, ValueError) as exc:
        return json.dumps({"error": f"sys_session_resolve_elicitation failed: {exc}"})
    if response.is_error:
        return _error_payload("sys_session_resolve_elicitation", response)
    return json.dumps(
        {
            "session_id": target,
            "elicitation_id": elicitation_id,
            "action": action,
            "resolved": True,
        }
    )
