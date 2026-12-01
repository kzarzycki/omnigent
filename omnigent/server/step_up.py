"""Fresh re-authentication (step-up) for privileged actions, independent of the auth method.

A privileged action (approving a hard-approval card, enrolling a passkey) never
trusts the ambient session cookie alone: the caller must prove a *fresh*
authentication first. Which proof is available depends on how the deployment
authenticates and on what the user has set up:

* ``passkey``: a WebAuthn assertion from an enrolled passkey (verified by the
  approval broker or the passkeys routes, as before).
* ``password``: the account password (``accounts`` auth), checked on the request.
* ``oidc``: a fresh OIDC login (``prompt=login`` + ``max_age``) whose id_token
  ``auth_time`` postdates the demand, for the same identity.

The OIDC proof needs a browser round-trip through the IdP, so it is carried by a
:class:`StepUpTicket`: the server issues one bound to the user, the purpose and a
digest of the exact pending action (an approval's request id and grant options,
or a passkey enrolment); ``/auth/callback`` marks it verified after a fresh
re-authentication of the same identity; the privileged route then consumes it
once. Tickets live in process memory with a short TTL, like the broker's
WebAuthn challenges.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

StepUpMethod = Literal["passkey", "password", "oidc"]
StepUpPurpose = Literal["approval", "passkey_enrol"]

STEP_UP_TICKET_TTL_SECONDS = 300
_MAX_TICKETS = 1024
# The IdP clock and ours may disagree by a few seconds; an auth_time a little
# before the demand is still not a reused session minutes old.
_AUTH_TIME_SKEW_SECONDS = 5


class StepUpError(Exception):
    """Raised when a step-up ticket is missing, expired, mismatched, or unverified."""


@dataclass
class StepUpTicket:
    """One pending OIDC step-up, bound to a user and a specific pending action."""

    id: str
    user_id: str
    purpose: StepUpPurpose
    binding: str
    issued_at: int
    expires_mono: float
    verified_at: int | None = None
    auth_time: int | None = None


def approval_binding(
    *,
    request_id: str,
    user_id: str,
    action_kind: str,
    target_pattern: str,
    duration: str,
    scope_type: str,
    scope_value: str | None,
) -> str:
    """Return the digest binding a step-up to one approval card and its grant options."""
    return _digest(
        {
            "purpose": "approval",
            "request_id": request_id,
            "user_id": user_id,
            "action_kind": action_kind,
            "target_pattern": target_pattern,
            "duration": duration,
            "scope_type": scope_type,
            "scope_value": scope_value,
        }
    )


def passkey_enrol_binding(user_id: str) -> str:
    """Return the digest binding a step-up to enrolling a passkey for *user_id*."""
    return _digest({"purpose": "passkey_enrol", "user_id": user_id})


def _digest(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def oidc_step_up_available(auth_provider: object | None) -> bool:
    """Whether the active auth provider can prove a fresh OIDC re-authentication.

    True for a generic OIDC provider that sends ``prompt=login`` on re-auth.
    GitHub OAuth has no re-authentication parameter and no ``auth_time``, and
    a provider configured with ``OMNIGENT_OIDC_REAUTH_PROMPT=0`` cannot be asked
    to re-authenticate, so neither can serve as step-up.
    """
    if auth_provider is None or getattr(auth_provider, "_source", None) != "oidc":
        return False
    config = getattr(auth_provider, "_oidc_config", None)
    if config is None:
        return False
    return getattr(config, "provider_type", "oidc") != "github" and bool(
        getattr(config, "reauth_prompt", True)
    )


def oidc_step_up_login_url(*, base_path: str, ticket_id: str, return_to: str | None) -> str:
    """Return the ``/auth/login`` URL that re-authenticates for *ticket_id*.

    The browser comes back to *return_to* (a same-origin path, re-sanitized by
    ``/auth/login``) with ``step_up=<ticket_id>`` added, so the page can finish
    the pending action.
    """
    path = return_to if return_to and return_to.startswith("/") else "/"
    parts = urlsplit(path)
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != "step_up"]
    query.append(("step_up", ticket_id))
    back = urlunsplit(("", "", parts.path, urlencode(query), parts.fragment))
    login = urlencode({"reauth": "1", "step_up": ticket_id, "return_to": back})
    return f"{base_path}/auth/login?{login}"


class StepUpService:
    """Issues, verifies (from the OIDC callback), and consumes single-use step-up tickets."""

    def __init__(
        self,
        *,
        clock: Callable[[], int] | None = None,
        ttl_seconds: int = STEP_UP_TICKET_TTL_SECONDS,
    ) -> None:
        self._clock: Callable[[], int] = clock or (lambda: int(time.time()))
        self._ttl_seconds = ttl_seconds
        self._lock = threading.Lock()
        self._tickets: dict[str, StepUpTicket] = {}

    def _prune_locked(self, now_mono: float) -> None:
        if len(self._tickets) >= _MAX_TICKETS:
            self._tickets = {k: v for k, v in self._tickets.items() if v.expires_mono > now_mono}
            while len(self._tickets) >= _MAX_TICKETS:
                self._tickets.pop(next(iter(self._tickets)))

    def begin(self, *, user_id: str, purpose: StepUpPurpose, binding: str) -> StepUpTicket:
        """Issue an unverified ticket for *user_id*, bound to *purpose* and *binding*."""
        now_mono = time.monotonic()
        ticket = StepUpTicket(
            id=f"stepup_{secrets.token_urlsafe(24)}",
            user_id=user_id,
            purpose=purpose,
            binding=binding,
            issued_at=int(self._clock()),
            expires_mono=now_mono + self._ttl_seconds,
        )
        with self._lock:
            self._prune_locked(now_mono)
            self._tickets[ticket.id] = ticket
        return ticket

    def record_oidc_reauth(
        self, ticket_id: str, *, identity: str, auth_time: int | None
    ) -> StepUpTicket:
        """Mark *ticket_id* verified by a fresh OIDC login of *identity* at *auth_time*.

        :raises StepUpError: when the ticket is unknown, expired or already
            verified, *identity* is not the ticket's user, or *auth_time* is
            missing or predates the ticket (the IdP reused an older session).
        """
        with self._lock:
            ticket = self._tickets.get(ticket_id)
            if ticket is None or ticket.expires_mono <= time.monotonic():
                self._tickets.pop(ticket_id, None)
                raise StepUpError("Re-authentication request is missing or expired")
            if ticket.verified_at is not None:
                raise StepUpError("Re-authentication request was already used")
            if not hmac.compare_digest(ticket.user_id, identity):
                # A different identity signed in at the IdP: never let it satisfy
                # another user's pending action. Burn the ticket.
                self._tickets.pop(ticket_id, None)
                raise StepUpError("Re-authenticated as a different user")
            if auth_time is None:
                raise StepUpError("Identity provider did not report when the user authenticated")
            if auth_time < ticket.issued_at - _AUTH_TIME_SKEW_SECONDS:
                raise StepUpError("Identity provider did not re-authenticate the user")
            ticket.verified_at = int(self._clock())
            ticket.auth_time = auth_time
            return ticket

    def consume(
        self, ticket_id: str, *, user_id: str, purpose: StepUpPurpose, binding: str
    ) -> StepUpTicket:
        """Consume a verified ticket for exactly this user, purpose and action (single use).

        :raises StepUpError: when the ticket is unknown, expired, unverified, or
            bound to a different user, purpose or action.
        """
        with self._lock:
            ticket = self._tickets.get(ticket_id)
            if ticket is None or ticket.expires_mono <= time.monotonic():
                self._tickets.pop(ticket_id, None)
                raise StepUpError("Re-authentication is missing or expired")
            if ticket.user_id != user_id:
                raise StepUpError("Re-authentication was for a different user")
            if ticket.verified_at is None:
                raise StepUpError("Re-authentication has not completed")
            if ticket.purpose != purpose or not hmac.compare_digest(ticket.binding, binding):
                raise StepUpError("Re-authentication was for a different action or options")
            del self._tickets[ticket_id]
            return ticket
