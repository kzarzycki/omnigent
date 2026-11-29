"""Adapt peer messages to the existing session event API."""

import json
import time
from typing import Any

import httpx

from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.session_host import normalize_session_id
from omnigent.tools.builtins.session_message import (
    SESSION_MESSAGE_MAX_CHARS,
    peer_session_messaging_enabled,
)

# A queued message older than this is dropped instead of landing out of context.
DEFAULT_MESSAGE_TTL_SECONDS = 3600
MAX_MESSAGE_TTL_SECONDS = 7 * 24 * 3600
# Definite refusal codes returned as structured errors even on 5xx (e.g. 503 host_offline).
_STRUCTURED_REFUSAL_CODES = frozenset({"session_archived", "host_offline"})


def _extract_structured_error(response: httpx.Response) -> tuple[str | None, str | None]:
    """Return ``(error_code, message)`` from a server JSON error body when present."""
    try:
        payload = response.json()
    except ValueError:
        return None, None
    if not isinstance(payload, dict):
        return None, None
    error = payload.get("error")
    if isinstance(error, dict):
        code = error.get("code")
        message = error.get("message")
        return (
            code if isinstance(code, str) else None,
            message if isinstance(message, str) else None,
        )
    return None, None


async def execute_message_tool(
    args: dict[str, Any], client: httpx.AsyncClient | None, source_id: str | None
) -> str:
    try:
        target = normalize_session_id(args.get("session_id"))
    except ValueError:
        return json.dumps({"error": "Provide a valid session_id (UUID or numeric managed ID)"})
    message = args.get("message")
    if (
        not isinstance(message, str)
        or not message.strip()
        or len(message) > SESSION_MESSAGE_MAX_CHARS
    ):
        return json.dumps(
            {"error": f"Provide a non-blank message of 1–{SESSION_MESSAGE_MAX_CHARS} characters"}
        )
    unarchive = args.get("unarchive", False)
    if not isinstance(unarchive, bool):
        return json.dumps({"error": "unarchive must be a boolean"})
    if client is None or source_id is None:
        return json.dumps({"error": "Session messaging requires an authenticated runner"})
    if not peer_session_messaging_enabled():
        return json.dumps({"error": "Messaging other sessions is disabled on this runner"})
    try:
        path = f"/v1/sessions/{target}/events"
        ttl = args.get("expires_in_seconds", DEFAULT_MESSAGE_TTL_SECONDS)
        if (
            isinstance(ttl, bool)
            or not isinstance(ttl, int)
            or not 1 <= ttl <= MAX_MESSAGE_TTL_SECONDS
        ):
            ttl = DEFAULT_MESSAGE_TTL_SECONDS
        data: dict[str, Any] = {"message": message, "expires_at": time.time() + ttl}
        if unarchive:
            data["unarchive"] = True
        payload = {
            "type": "session_message",
            "data": data,
        }
        headers = {ORCHESTRATION_SOURCE_HEADER: source_id}
        response = await client.post(path, headers=headers, json=payload, timeout=60)
        error_code, error_message = _extract_structured_error(response)
        if error_code in _STRUCTURED_REFUSAL_CODES:
            return json.dumps(
                {
                    "error": error_message or "Session message refused",
                    "error_code": error_code,
                    "detail": response.text[:1000],
                }
            )
        if response.status_code >= 500 or response.status_code in (408, 429):
            raise httpx.HTTPError("Delivery acknowledgement unavailable")
    except (httpx.HTTPError, ValueError):
        return json.dumps(
            {"error": "Delivery could not be confirmed; do not automatically resend"}
        )
    if response.is_error:
        refusal: dict[str, Any] = {
            "error": "Session message refused",
            "detail": response.text[:1000],
        }
        if error_code is not None:
            refusal["error_code"] = error_code
        return json.dumps(refusal)
    try:
        acknowledgement = response.json()
        if not isinstance(acknowledgement, dict) or not isinstance(
            acknowledgement.get("queued"), bool
        ):
            raise ValueError("Expected a delivery acknowledgement with boolean queued")
        if acknowledgement.get("denied") is True:
            acknowledgement["error"] = (
                f"Session message denied by policy: {acknowledgement.get('reason', 'Denied')}"
            )
        return json.dumps(acknowledgement)
    except ValueError:
        return json.dumps(
            {"error": "Delivery could not be confirmed; do not automatically resend"}
        )
