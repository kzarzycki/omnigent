"""Fresh re-authentication (step-up) for privileged actions, independent of the auth method.

A privileged action (approving a hard-approval card, enrolling a passkey) never
trusts the ambient session cookie alone: the caller must prove a *fresh*
authentication first. Which proof is available depends on how the deployment
authenticates and on what the user has set up:

* ``passkey``: a WebAuthn assertion from an enrolled passkey (verified by the
  approval broker or the passkeys routes, as before); off with
  ``OMNIGENT_APPROVAL_STEP_UP=oidc`` (:func:`passkeys_allowed`).
* ``password``: the account password (``accounts`` auth), checked on the request.
* ``oidc``: a fresh OIDC login (``prompt=login`` + ``max_age``) whose id_token
  ``auth_time`` postdates the demand, for the same identity.

The OIDC proof needs a browser round-trip through the IdP, so it is carried by a
:class:`StepUpTicket`: the server issues one bound to the user, the purpose, a
digest of the exact pending action (an approval's request id and grant options,
or a passkey enrolment) and the browser that asked for it (an HttpOnly cookie,
:data:`STEP_UP_BROWSER_COOKIE`); ``/auth/login`` and ``/auth/callback`` only
proceed in that browser, the callback marks the ticket verified after a fresh
re-authentication of the same identity, and the privileged route consumes it
once, again only from that browser. So a ticket an agent starts cannot be
completed by luring the owner to a sign-in link, and a ticket the owner verifies
cannot be redeemed by another client. Tickets live in process memory with a
short TTL, like the broker's WebAuthn challenges.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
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
AUTH_TIME_SKEW_SECONDS = 5
# HttpOnly cookie naming the browser that started a step-up (random, per browser).
STEP_UP_BROWSER_COOKIE = "omnigent_step_up_browser"
# Over HTTPS the cookie takes the ``__Host-`` prefix (like ``__Host-ap_session``): the browser
# then refuses it unless it is Secure, host-only and Path=/, which blocks subdomain cookie tossing.
STEP_UP_BROWSER_COOKIE_SECURE = "__Host-" + STEP_UP_BROWSER_COOKIE
# ``oidc``: approvals are confirmed by a fresh SSO sign-in only; passkey approval and
# passkey enrolment are off. Unset keeps passkeys alongside the deployment's sign-in.
APPROVAL_STEP_UP_ENV = "OMNIGENT_APPROVAL_STEP_UP"
PASSKEYS_OFF_MESSAGE = (
    f"Passkeys are turned off on this server ({APPROVAL_STEP_UP_ENV}=oidc); "
    "confirm with a fresh sign-in instead"
)


def passkeys_allowed(environ: dict[str, str] | None = None) -> bool:
    """Whether this server offers passkey approval and enrolment, from :data:`APPROVAL_STEP_UP_ENV`.

    :param environ: The environment to read, ``os.environ`` when ``None``.
    :returns: ``False`` when it is ``oidc``, ``True`` when unset or blank.
    :raises RuntimeError: For any other value, so a typo cannot leave passkeys on.
    """
    raw = (os.environ if environ is None else environ).get(APPROVAL_STEP_UP_ENV, "")
    value = raw.strip().lower()
    if value not in {"", "oidc"}:
        raise RuntimeError(f"{APPROVAL_STEP_UP_ENV} must be unset or 'oidc', not {raw!r}")
    return value != "oidc"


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
    browser_digest: str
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
    exec_constraints: dict[str, Any] | None = None,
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
            "exec_constraints": exec_constraints,
        }
    )


def passkey_enrol_binding(user_id: str) -> str:
    """Return the digest binding a step-up to enrolling a passkey for *user_id*."""
    return _digest({"purpose": "passkey_enrol", "user_id": user_id})


def _digest(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _browser_digest(browser_secret: str | None) -> str | None:
    if not browser_secret:
        return None
    return hashlib.sha256(browser_secret.encode("utf-8")).hexdigest()


def browser_secret_from(request: Any, *, secure: bool | None = None) -> str | None:
    """Return the step-up browser cookie a request carries, if any.

    Under HTTPS (``secure=True``) only the ``__Host-`` cookie counts: an unprefixed one can be
    tossed from a sibling subdomain, so it is ignored. Over HTTP only the plain name counts.
    ``None`` (config unknown) accepts either.
    """
    names = {
        True: (STEP_UP_BROWSER_COOKIE_SECURE,),
        False: (STEP_UP_BROWSER_COOKIE,),
        None: (STEP_UP_BROWSER_COOKIE_SECURE, STEP_UP_BROWSER_COOKIE),
    }[secure]
    for name in names:
        value = request.cookies.get(name)
        if isinstance(value, str) and value:
            return value
    return None


def step_up_cookies_secure(auth_provider: object | None) -> bool | None:
    """Whether the auth config serves over HTTPS (its ``secure_cookies``); ``None`` if unknown.

    Derived from the configured external origin (OIDC ``redirect_uri`` / accounts ``base_url``),
    so it stays true behind a TLS-terminating proxy where ``request.url.scheme`` is ``http``.
    """
    for attr in ("_oidc_config", "_accounts_config"):
        config = getattr(auth_provider, attr, None)
        secure = getattr(config, "secure_cookies", None)
        if isinstance(secure, bool):
            return secure
    return None


def bind_browser(request: Any, response: Any, *, secure: bool | None = None) -> str:
    """Return this browser's step-up secret, setting the HttpOnly cookie when it has none.

    :param secure: Whether to set ``Secure`` and the ``__Host-`` prefix, normally
        :func:`step_up_cookies_secure`. ``None`` falls back to the request scheme.
        Plain HTTP (local dev) gets the unprefixed name, since browsers drop ``__Host-`` there.
    """
    if secure is None:
        secure = request.url.scheme == "https"
    secret = browser_secret_from(request, secure=secure)
    if secret is None:
        secret = secrets.token_urlsafe(32)
    response.set_cookie(
        key=STEP_UP_BROWSER_COOKIE_SECURE if secure else STEP_UP_BROWSER_COOKIE,
        value=secret,
        max_age=STEP_UP_TICKET_TTL_SECONDS * 2,
        httponly=True,
        secure=secure,
        samesite="lax",
        path="/",
    )
    return secret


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
    path = return_to if return_to and return_to.startswith("/") else f"{base_path}/"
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

    def begin(
        self, *, user_id: str, purpose: StepUpPurpose, binding: str, browser_secret: str
    ) -> StepUpTicket:
        """Issue an unverified ticket for *user_id*, bound to *purpose*, *binding*, the browser."""
        browser_digest = _browser_digest(browser_secret)
        if browser_digest is None:
            raise StepUpError("Re-authentication must start from a browser")
        now_mono = time.monotonic()
        ticket = StepUpTicket(
            id=f"stepup_{secrets.token_urlsafe(24)}",
            user_id=user_id,
            purpose=purpose,
            binding=binding,
            issued_at=int(self._clock()),
            expires_mono=now_mono + self._ttl_seconds,
            browser_digest=browser_digest,
        )
        with self._lock:
            self._prune_locked(now_mono)
            self._tickets[ticket.id] = ticket
        return ticket

    def _check_browser(self, ticket: StepUpTicket, browser_secret: str | None) -> None:
        digest = _browser_digest(browser_secret)
        if digest is None or not hmac.compare_digest(ticket.browser_digest, digest):
            raise StepUpError("Re-authentication was started in a different browser")

    def check_browser(self, ticket_id: str, browser_secret: str | None) -> None:
        """Refuse a sign-in for *ticket_id* from any browser but the one that started it."""
        with self._lock:
            ticket = self._tickets.get(ticket_id)
            if ticket is None or ticket.expires_mono <= time.monotonic():
                raise StepUpError("Re-authentication request is missing or expired")
            if ticket.verified_at is not None:
                raise StepUpError("Re-authentication request was already used")
            self._check_browser(ticket, browser_secret)

    def record_oidc_reauth(
        self,
        ticket_id: str,
        *,
        identity: str,
        auth_time: int | None,
        browser_secret: str | None,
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
            self._check_browser(ticket, browser_secret)
            if not hmac.compare_digest(ticket.user_id, identity):
                # A different identity signed in at the IdP: never let it satisfy
                # another user's pending action. Burn the ticket.
                self._tickets.pop(ticket_id, None)
                raise StepUpError("Re-authenticated as a different user")
            if auth_time is None:
                raise StepUpError("Identity provider did not report when the user authenticated")
            if auth_time < ticket.issued_at - AUTH_TIME_SKEW_SECONDS:
                raise StepUpError("Identity provider did not re-authenticate the user")
            ticket.verified_at = int(self._clock())
            ticket.auth_time = auth_time
            return ticket

    def consume(
        self,
        ticket_id: str,
        *,
        user_id: str,
        purpose: StepUpPurpose,
        binding: str,
        browser_secret: str | None,
    ) -> StepUpTicket:
        """Consume a verified ticket for exactly this user, purpose, action and browser (once).

        :raises StepUpError: when the ticket is unknown, expired, unverified, or
            bound to a different user, purpose, action or browser.
        """
        with self._lock:
            ticket = self._tickets.get(ticket_id)
            if ticket is None or ticket.expires_mono <= time.monotonic():
                self._tickets.pop(ticket_id, None)
                raise StepUpError("Re-authentication is missing or expired")
            if ticket.user_id != user_id:
                raise StepUpError("Re-authentication was for a different user")
            self._check_browser(ticket, browser_secret)
            if ticket.verified_at is None:
                raise StepUpError("Re-authentication has not completed")
            if ticket.purpose != purpose or not hmac.compare_digest(ticket.binding, binding):
                raise StepUpError("Re-authentication was for a different action or options")
            del self._tickets[ticket_id]
            return ticket
