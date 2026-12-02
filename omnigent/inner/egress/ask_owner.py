"""Ask the session's owner before the egress proxy answers 403 to an unlisted request.

The proxy runs in the runner, outside the sandbox, so the agent cannot edit it or read its
credentials. With the ``egress_ask_owner`` feature on, a request that no static rule allows is
handed to an :class:`EgressAskOwner`; the broker-backed one raises an Inbox card through
``POST /v1/approvals/egress-requests``, then long-polls the card's decision for at most
:data:`DEFAULT_EGRESS_HOLD_SECONDS`. Anything but an explicit approval (deny, hold timeout, broker
timeout, an unreachable or refusing server) is a refusal: the proxy fails closed.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import quote

import httpx

logger = logging.getLogger(__name__)

# How long the proxy holds a client's connection while a card is pending. `curl` and `git`
# wait it out; `pip` times out its reads sooner and retries, which the grant then satisfies.
DEFAULT_EGRESS_HOLD_SECONDS = 90.0
HOLD_TIMEOUT_REASON = "approval requested; retry once the owner approves"
_WAIT_POLL_SECONDS = 25.0
_REQUEST_TIMEOUT = httpx.Timeout(10.0, read=40.0)


@dataclass(frozen=True)
class AskDecision:
    """The owner's answer for one request: allowed, or the reason it is refused."""

    allowed: bool
    reason: str = ""


class EgressAskOwner(Protocol):
    """What the egress proxy asks when no static rule allows a request."""

    async def ask(self, method: str, host: str, path: str) -> AskDecision:
        """Return whether the owner lets this one request through (never raises)."""
        ...


class BrokerEgressAskOwner:
    """An :class:`EgressAskOwner` that raises cards on the Omnigent server's approval broker.

    :param client_factory: Builds a server client (base URL and credentials) for one ask, closed
        afterwards. The proxy runs on its own event loop, so a client of the runner's loop is
        never shared.
    :param session_id: The session whose egress this proxy serves, so the card names it and the
        server verifies it belongs to the caller.
    :param host_id: The host the session is bound to, if any.
    :param hold_seconds: Longest the client's connection is held for a decision.
    """

    def __init__(
        self,
        *,
        client_factory: Callable[[], httpx.AsyncClient],
        session_id: str,
        host_id: str | None = None,
        harness: str | None = None,
        hold_seconds: float = DEFAULT_EGRESS_HOLD_SECONDS,
    ) -> None:
        self._client_factory = client_factory
        self._session_id = session_id
        self._host_id = host_id
        self._harness = harness
        self._hold_seconds = hold_seconds

    async def ask(self, method: str, host: str, path: str) -> AskDecision:
        """Raise (or join) a card and wait up to the hold; fail closed on any error."""
        try:
            async with self._client_factory() as client:
                return await self._ask(client, method, host, path)
        except Exception as exc:  # noqa: BLE001 — every failure is a refusal
            logger.warning("egress ask-owner failed for %s %s: %s", method, host, exc)
            return AskDecision(False, f"approval unavailable: {type(exc).__name__}")

    async def _ask(
        self, client: httpx.AsyncClient, method: str, host: str, path: str
    ) -> AskDecision:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._hold_seconds
        payload: dict[str, object] = {
            "method": method,
            "host": host,
            "path": path,
            "session_id": self._session_id,
        }
        if self._host_id:
            payload["host_id"] = self._host_id
        if self._harness:
            payload["harness"] = self._harness
        resp = await client.post(
            "/v1/approvals/egress-requests", json=payload, timeout=_REQUEST_TIMEOUT
        )
        if resp.status_code == 200:
            return _decision(resp.json())
        if resp.status_code != 202:
            return AskDecision(False, f"approval refused (HTTP {resp.status_code})")
        request_id = str(resp.json().get("request_id") or "")
        if not request_id:
            return AskDecision(False, "approval unavailable: no request id")
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                return AskDecision(False, HOLD_TIMEOUT_REASON)
            poll = await client.get(
                f"/v1/approvals/requests/{quote(request_id, safe='')}/wait",
                params={"timeout": max(0.1, min(_WAIT_POLL_SECONDS, remaining))},
                timeout=_REQUEST_TIMEOUT,
            )
            if poll.status_code != 200:
                return AskDecision(False, f"approval refused (HTTP {poll.status_code})")
            body = poll.json()
            if body.get("status") != "pending":
                return _decision(body)


def _decision(body: dict[str, object]) -> AskDecision:
    if body.get("approved") is True:
        return AskDecision(True)
    reason = str(body.get("reason") or body.get("status") or "denied")
    return AskDecision(False, reason)


# The runner installs one provider at startup, only with the feature on; a process without one
# (every unsandboxed or flag-off path) never asks, which is today's behaviour.
EgressAskOwnerProvider = Callable[[str | None], EgressAskOwner | None]
_provider: EgressAskOwnerProvider | None = None


def set_egress_ask_owner_provider(provider: EgressAskOwnerProvider | None) -> None:
    """Install (or clear, with ``None``) this process's egress ask-owner provider."""
    global _provider
    _provider = provider


def egress_ask_owner_for(session_id: str | None) -> EgressAskOwner | None:
    """The ask-owner for *session_id*'s proxy, or ``None`` when asking is off or unattributed."""
    if _provider is None or not session_id:
        return None
    return _provider(session_id)
