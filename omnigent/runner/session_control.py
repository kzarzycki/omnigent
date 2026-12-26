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


async def execute_session_move(
    args: dict[str, Any],
    client: httpx.AsyncClient | None,
    source_id: str | None,
) -> str:
    """Move an owned session to another host and/or agent via the server REST API."""
    try:
        target = normalize_session_id(args.get("session_id"))
    except ValueError:
        return json.dumps({"error": "Provide a valid session_id (UUID or numeric managed ID)"})
    if client is None or source_id is None:
        return json.dumps({"error": "sys_session_move requires an authenticated runner"})

    try:
        normalized_source = normalize_session_id(source_id)
    except ValueError:
        normalized_source = source_id.strip()
    if normalized_source == target:
        return json.dumps({"error": "A session cannot move itself via sys_session_move"})

    raw_host_id = args.get("host_id")
    raw_workspace = args.get("workspace")
    raw_agent_id = args.get("agent_id")
    raw_model = args.get("model")

    host_id = raw_host_id.strip() if isinstance(raw_host_id, str) and raw_host_id.strip() else None
    workspace = (
        raw_workspace.strip() if isinstance(raw_workspace, str) and raw_workspace.strip() else None
    )
    agent_id = (
        raw_agent_id.strip() if isinstance(raw_agent_id, str) and raw_agent_id.strip() else None
    )
    model = raw_model.strip() if isinstance(raw_model, str) and raw_model.strip() else None

    if host_id is None and workspace is None and agent_id is None and model is None:
        return json.dumps(
            {
                "error": (
                    "sys_session_move requires at least one of 'host_id', 'workspace', "
                    "'agent_id', or 'model'"
                )
            }
        )

    headers = {ORCHESTRATION_SOURCE_HEADER: source_id}

    # 1. Inspect current session binding.
    try:
        snap_resp = await client.get(
            f"/v1/sessions/{target}",
            headers=headers,
            params={"include_items": "false"},
            timeout=30.0,
        )
    except (httpx.HTTPError, ValueError) as exc:
        return json.dumps({"error": f"sys_session_move failed: {exc}"})
    if snap_resp.is_error:
        return _error_payload("sys_session_move", snap_resp)
    try:
        snap = snap_resp.json()
    except ValueError:
        return json.dumps({"error": "sys_session_move received malformed session snapshot"})
    if not isinstance(snap, dict):
        return json.dumps({"error": "sys_session_move received malformed session snapshot"})

    prev_host_id = snap.get("host_id") if isinstance(snap.get("host_id"), str) else None
    prev_workspace = snap.get("workspace") if isinstance(snap.get("workspace"), str) else None
    prev_runner_id = snap.get("runner_id") if isinstance(snap.get("runner_id"), str) else None
    prev_agent_id = snap.get("agent_id") if isinstance(snap.get("agent_id"), str) else None

    dest_host_id = host_id or prev_host_id
    dest_workspace = workspace or prev_workspace
    if not dest_host_id:
        return json.dumps(
            {"error": "Target session has no host_id; provide 'host_id' explicitly."}
        )
    if not dest_workspace:
        return json.dumps(
            {"error": "Target session has no workspace; provide 'workspace' explicitly."}
        )

    # 2. Stop and release the active runner if one is bound.
    if prev_runner_id:
        try:
            stop_resp = await client.post(
                f"/v1/sessions/{target}/events",
                headers=headers,
                json={"type": "stop_session", "data": {}},
                timeout=60.0,
            )
            # Ignore 409/503 when the previous runner/host is already offline.
            if stop_resp.is_error and stop_resp.status_code not in (409, 503):
                return _error_payload("sys_session_move", stop_resp)
        except (httpx.HTTPError, ValueError) as exc:
            return json.dumps({"error": f"sys_session_move stop failed: {exc}"})

        try:
            patch_resp = await client.patch(
                f"/v1/sessions/{target}",
                headers=headers,
                json={"runner_id": "", "silent": True},
                timeout=30.0,
            )
        except (httpx.HTTPError, ValueError) as exc:
            return json.dumps({"error": f"sys_session_move release failed: {exc}"})
        if patch_resp.is_error:
            return _error_payload("sys_session_move", patch_resp)

    # 3. Launch runner on destination host (with optional agent_id / model).
    launch_body: dict[str, Any] = {
        "session_id": target,
        "workspace": dest_workspace,
    }
    if agent_id is not None:
        launch_body["agent_id"] = agent_id
    if model is not None:
        launch_body["model"] = model

    encoded_host = quote(dest_host_id, safe="")
    try:
        launch_resp = await client.post(
            f"/v1/hosts/{encoded_host}/runners",
            headers=headers,
            json=launch_body,
            timeout=90.0,
        )
    except (httpx.HTTPError, ValueError) as exc:
        return json.dumps({"error": f"sys_session_move launch failed: {exc}"})
    if launch_resp.is_error:
        return _error_payload("sys_session_move", launch_resp)
    try:
        launch_data = launch_resp.json()
    except ValueError:
        launch_data = {}
    if not isinstance(launch_data, dict):
        launch_data = {}

    return json.dumps(
        {
            "session_id": target,
            "from_host_id": prev_host_id,
            "to_host_id": dest_host_id,
            "from_agent_id": prev_agent_id,
            "to_agent_id": launch_data.get("agent_id", agent_id or prev_agent_id),
            "workspace": dest_workspace,
            "runner_id": launch_data.get("runner_id"),
            "status": launch_data.get("status", "launching"),
        }
    )
