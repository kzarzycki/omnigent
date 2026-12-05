"""Runner relay for harness egress ask-owner requests.

The harness emits ``egress_ask_owner.requested`` when an SDK worker's egress
proxy encounters an unlisted request; the runner resolves it via the runner's
session-attributed :func:`egress_ask_owner_for` provider (raising/joining an
Inbox approval card on the server) and posts the decision back to the harness
as an ``egress_ask_owner_decision`` inbound event.
"""

from __future__ import annotations

import logging

import httpx

from omnigent.inner.egress.ask_owner import AskDecision, egress_ask_owner_for
from omnigent.runner.policy_proxy import _DEAD_HARNESS_CHANNEL_ERRORS

_logger = logging.getLogger("omnigent.runner.app")


async def relay_egress_ask_owner(
    *,
    harness_client: httpx.AsyncClient,
    conversation_id: str,
    request_id: str,
    method: str,
    host: str,
    path: str,
) -> None:
    """Resolve one harness egress ask-owner request and post the decision back."""
    ask_owner = egress_ask_owner_for(conversation_id)
    if ask_owner is None:
        decision = AskDecision(False, "egress ask-owner disabled")
    else:
        try:
            decision = await ask_owner.ask(method, host, path)
        except Exception as exc:  # noqa: BLE001 — fail closed on any error
            _logger.warning(
                "Egress ask-owner relay failed for %s (%s %s): %s",
                request_id,
                method,
                host,
                exc,
                extra={"session_id": conversation_id},
            )
            decision = AskDecision(False, f"approval unavailable: {type(exc).__name__}")

    body = {
        "type": "egress_ask_owner_decision",
        "request_id": request_id,
        "allowed": decision.allowed,
        "reason": decision.reason,
    }
    for attempt in range(2):
        try:
            resp = await harness_client.post(
                f"/v1/sessions/{conversation_id}/events",
                json=body,
                timeout=30.0,
            )
        except _DEAD_HARNESS_CHANNEL_ERRORS as exc:
            _logger.warning(
                "Egress ask-owner decision %s hit dead harness channel (attempt %d/2): %s",
                request_id,
                attempt + 1,
                exc,
                extra={"session_id": conversation_id},
            )
            continue
        except Exception:
            _logger.warning(
                "Failed to deliver egress ask-owner decision %s to harness",
                request_id,
                exc_info=True,
                extra={"session_id": conversation_id},
            )
            return
        if 200 <= resp.status_code < 300:
            return
        _logger.warning(
            "Egress ask-owner decision %s delivery got HTTP %d (attempt %d/2)",
            request_id,
            resp.status_code,
            attempt + 1,
            extra={"session_id": conversation_id},
        )
