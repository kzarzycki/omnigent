"""Fresh re-authentication (step-up) for privileged actions: one flow for every auth method.

A privileged action (approving a hard-approval card, enrolling a passkey) never
trusts the ambient session cookie alone. The caller first runs ``/auth/reauth``
(:mod:`omnigent.server.routes.reauth`), which this module backs:

1. **Challenge.** :meth:`StepUpService.begin` issues one for a user and one exact
   action (:class:`StepUpAction`). It lasts :data:`CHALLENGE_TTL_SECONDS`.
2. **Fresh authentication**, by any method the user has:

   * ``passkey``: a user-verified WebAuthn assertion that signs the action's
     binding (:func:`step_up_binding`); off with ``OMNIGENT_APPROVAL_STEP_UP=oidc``
     (:func:`passkeys_allowed`).
   * ``password``: the account password (``accounts`` auth), rate limited per user.
   * ``oidc``: a fresh OIDC login (``prompt=login&max_age=0``) of the same identity
     whose id_token ``auth_time`` postdates the demand.

3. **Proof.** A single-use token bound to the same user, action and nonce, spent by
   the privileged route with :meth:`StepUpService.consume` within
   :data:`PROOF_TTL_SECONDS` of the authentication.

An OIDC login leaves the page, so it is also bound to the browser that asked for
it (an HttpOnly cookie, :data:`STEP_UP_BROWSER_COOKIE`): a challenge someone else
starts cannot be completed by luring the owner to a sign-in link. A mobile app can
run the whole step in a system browser tab: the tab claims the challenge with the
same cookie, and the proof travels back as a one-time code only the app's PKCE
verifier redeems (:mod:`omnigent.server.mobile_handoff`).

Challenges and proofs live in process memory, like the approval requests they
belong to, and only digests of their ids are kept. Every step that spends one pops
it under one lock, so of two concurrent attempts one fails.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import parse_qs, urlencode, urlsplit

from omnigent.server.mobile_handoff import MobileHandoffCodes
from omnigent.server.passwords import InvalidPasswordError, verify_password
from omnigent.server.routes._oauth import RATE_LIMITER_MAX_KEYS, SlidingWindowRateLimiter
from omnigent.server.webauthn_service import WebAuthnError, WebAuthnService

if TYPE_CHECKING:
    from omnigent.stores.approval_store import SqlAlchemyApprovalStore

StepUpMethod = Literal["passkey", "password", "oidc"]
StepUpPurpose = Literal["approval", "passkey_enrol"]

CHALLENGE_TTL_SECONDS = 60
# Counted from the authentication itself, so a detour through an app link adds nothing.
PROOF_TTL_SECONDS = 60
# How long the browser may stay at the identity provider once a challenge took it there, the
# same as any OIDC sign-in. Meanwhile that challenge accepts nothing but the provider's answer.
SSO_ROUND_TRIP_SECONDS = 300
_MAX_PENDING = 1024
# Wrong passwords one user may send before further tries are refused; a right one clears them.
PASSWORD_ATTEMPTS = 5
PASSWORD_WINDOW_SECONDS = 300
# Stored in a grant's ``passkey_id`` column when the fresh authentication was not a passkey.
STEP_UP_PASSWORD_PROOF_ID = "step_up:password"
STEP_UP_OIDC_PROOF_ID = "step_up:oidc"
# The page that runs a re-authentication for a mobile app, and where an OIDC login returns to.
REAUTH_PAGE_PATH = "/auth/reauth"
_WEB_RETURN_PATHS: dict[StepUpPurpose, str] = {
    "approval": "/inbox",
    "passkey_enrol": "/settings/passkeys",
}
# The IdP clock and ours may disagree by a few seconds; an auth_time a little
# before the demand is still not a reused session minutes old.
AUTH_TIME_SKEW_SECONDS = 5
# An auth_time further ahead than any sane clock (say, in milliseconds) proves no freshness.
_AUTH_TIME_MAX_AHEAD_SECONDS = 60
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
    """Whether passkey approval and enrolment are on, from :data:`APPROVAL_STEP_UP_ENV`.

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
    """Raised when a re-authentication, or its proof, is missing, expired or for another use."""


class StepUpRateLimitedError(StepUpError):
    """Raised when a user sent too many wrong passwords."""


@dataclass(frozen=True)
class StepUpAction:
    """The one action a re-authentication is for.

    :param approval_id: The approval request, or ``""`` when the action is not an approval.
    :param digest: SHA-256 of everything the action does, e.g. a command and its grant options.
    :param summary: What the re-authentication page shows; never part of the binding.
    """

    purpose: StepUpPurpose
    approval_id: str
    digest: str
    summary: dict[str, Any] = field(default_factory=dict, compare=False)


def approval_action(
    *,
    request_id: str,
    action_kind: str,
    target_pattern: str,
    duration: str,
    scope_type: str,
    scope_value: str | None,
    exec_constraints: dict[str, Any] | None = None,
    summary: dict[str, Any] | None = None,
) -> StepUpAction:
    """The action of approving one card's command with these exact grant options."""
    return StepUpAction(
        purpose="approval",
        approval_id=request_id,
        digest=_digest(
            {
                "action_kind": action_kind,
                "target_pattern": target_pattern,
                "duration": duration,
                "scope_type": scope_type,
                "scope_value": scope_value,
                "exec_constraints": exec_constraints,
            }
        ).hex(),
        summary=summary or {},
    )


PASSKEY_ENROL_ACTION = StepUpAction(purpose="passkey_enrol", approval_id="", digest="")


def step_up_binding(*, user_id: str, action: StepUpAction, nonce: bytes) -> bytes:
    """Return the digest that ties a re-authentication to its user, action and nonce.

    It is the WebAuthn challenge a passkey signs, and what a proof is checked against when it
    is spent, so neither works for another user, approval, command or grant option.
    """
    return _digest(
        {
            "v": 1,
            "user_id": user_id,
            "purpose": action.purpose,
            "approval_id": action.approval_id,
            "action_digest": action.digest,
            "nonce": nonce.hex(),
        }
    )


@dataclass(frozen=True)
class StepUpProof:
    """A completed re-authentication, good for one use of its action."""

    user_id: str
    nonce: bytes
    binding: bytes
    method: StepUpMethod
    # The passkey's id, or one of the STEP_UP_*_PROOF_ID constants.
    proof_id: str
    expires_mono: float


@dataclass(frozen=True)
class AppHandoff:
    """Where a re-authentication run in a browser tab returns to: an app link, bound by PKCE."""

    redirect_uri: str
    code_challenge: str


@dataclass
class _Challenge:
    user_id: str
    action: StepUpAction
    nonce: bytes
    issued_at: int
    expires_mono: float
    # None until the browser tab an app opened claims the challenge.
    browser_digest: str | None
    handoff: AppHandoff | None
    # The WebAuthn origin and RP id; None where the page's origin cannot run passkeys.
    webauthn: tuple[str, str] | None
    sso: Literal["started", "verified"] | None = None


@dataclass(frozen=True)
class StepUpChallenge:
    """What a page needs to run a re-authentication."""

    challenge_id: str
    user_id: str
    action: StepUpAction
    methods: list[StepUpMethod]
    passkey_options: dict[str, Any] | None
    handoff: AppHandoff | None
    sso_verified: bool


@dataclass(frozen=True)
class FinishedStepUp:
    """A finished re-authentication: a proof here, or an app link carrying a one-time code."""

    proof: str | None = None
    redirect_url: str | None = None


def _digest(payload: dict[str, Any]) -> bytes:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).digest()


def _key(secret: str) -> bytes:
    return hashlib.sha256(secret.encode("utf-8")).digest()


# The app's own link and nothing else: a code sent anywhere else would hand over the proof. Only
# what a plain host, path and query need, so no userinfo, fragment, space or backslash. The web
# client's mirror for sign-in links is APP_REDIRECT_RE in web/src/lib/mobileHandoff.ts.
_APP_REDIRECT_RE = re.compile(
    r"omnigent://[A-Za-z0-9][A-Za-z0-9.-]*(?::[0-9]{1,5})?"
    r"(?:/[A-Za-z0-9_.~%/-]*)?(?:\?[A-Za-z0-9_.~%=&+-]*)?"
)


def is_app_redirect(redirect_uri: str | None) -> bool:
    """Whether a one-time code may be sent to *redirect_uri*."""
    return (
        redirect_uri is not None
        and _APP_REDIRECT_RE.fullmatch(redirect_uri) is not None
        and "code" not in parse_qs(urlsplit(redirect_uri).query, keep_blank_values=True)
    )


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
        max_age=SSO_ROUND_TRIP_SECONDS * 2,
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


class StepUpService:
    """Issues challenges, verifies fresh authentications, and spends the proofs they yield."""

    def __init__(
        self,
        store: SqlAlchemyApprovalStore,
        webauthn: WebAuthnService,
        *,
        clock: Callable[[], int] | None = None,
    ) -> None:
        self._store = store
        self._webauthn = webauthn
        self._clock: Callable[[], int] = clock or (lambda: int(time.time()))
        self._lock = threading.Lock()
        self._challenges: dict[bytes, _Challenge] = {}
        self._proofs: dict[bytes, StepUpProof] = {}
        self._handoffs: MobileHandoffCodes[StepUpProof] = MobileHandoffCodes()
        self._password_attempts = SlidingWindowRateLimiter(
            PASSWORD_ATTEMPTS, PASSWORD_WINDOW_SECONDS, RATE_LIMITER_MAX_KEYS
        )
        self._oidc = False
        self._password_hash_lookup: Callable[[str], str | None] | None = None
        self._passkeys_allowed = True

    # ── What this deployment offers ───────────────────────────────

    def configure(
        self,
        *,
        oidc: bool = False,
        password_hash_lookup: Callable[[str], str | None] | None = None,
        passkeys: bool = True,
    ) -> None:
        """Set the methods this deployment offers.

        :param oidc: The auth provider can force a fresh OIDC re-authentication
            (see :func:`oidc_step_up_available`).
        :param password_hash_lookup: Returns a user's account password hash, or
            ``None`` when the account has no password (``accounts`` auth).
        :param passkeys: ``False`` turns passkey approval and enrolment off
            (see :func:`passkeys_allowed`).
        """
        self._oidc = oidc
        self._password_hash_lookup = password_hash_lookup
        self._passkeys_allowed = passkeys

    @property
    def passkeys_allowed(self) -> bool:
        """Whether this server offers passkey approval and passkey enrolment."""
        return self._passkeys_allowed

    def require_passkeys_allowed(self) -> None:
        """Refuse a passkey, or enrolling one, on a server that confirms by SSO only.

        :raises StepUpError: When passkeys are off.
        """
        if not self._passkeys_allowed:
            raise StepUpError(PASSKEYS_OFF_MESSAGE)

    def methods(self, user_id: str) -> list[StepUpMethod]:
        """Fresh re-authentication methods *user_id* can use, fastest first.

        A passkey when one is enrolled, then the deployment's own sign-in: a
        fresh OIDC login when the provider can force one, the account password
        when the account has one. An empty list means approvals fail closed.
        """
        methods: list[StepUpMethod] = []
        if self._passkeys_allowed and self._store.count_passkeys(user_id) > 0:
            methods.append("passkey")
        if self._oidc:
            methods.append("oidc")
        if self.password_hash_for(user_id) is not None:
            methods.append("password")
        return methods

    def password_hash_for(self, user_id: str) -> str | None:
        """The account password hash that re-authenticates *user_id*, if there is one."""
        if self._password_hash_lookup is None:
            return None
        return self._password_hash_lookup(user_id)

    # ── Challenge ─────────────────────────────────────────────────

    def begin(
        self,
        *,
        user_id: str,
        action: StepUpAction,
        browser_secret: str | None,
        webauthn: tuple[str, str] | None,
        handoff: AppHandoff | None = None,
    ) -> StepUpChallenge:
        """Issue a challenge for *user_id* to re-authenticate for exactly *action*.

        :param browser_secret: The calling browser's cookie. Ignored with *handoff*: the tab
            the app opens claims the challenge with :meth:`open` instead.
        :param webauthn: The ``(origin, rp_id)`` a passkey assertion must come from.
        :raises StepUpError: When the user has no way to re-authenticate here.
        """
        challenge_id = f"reauth_{secrets.token_urlsafe(32)}"
        now = time.monotonic()
        challenge = _Challenge(
            user_id=user_id,
            action=action,
            nonce=secrets.token_bytes(32),
            issued_at=int(self._clock()),
            expires_mono=now + CHALLENGE_TTL_SECONDS,
            browser_digest=None if handoff is not None else _browser_digest(browser_secret),
            handoff=handoff,
            webauthn=webauthn,
        )
        view = self._view(challenge_id, challenge)
        if not view.methods:
            raise StepUpError("This account has no way to re-authenticate on this server")
        with self._lock:
            _make_room(self._challenges, now)
            self._challenges[_key(challenge_id)] = challenge
        return view

    def _view(self, challenge_id: str, challenge: _Challenge) -> StepUpChallenge:
        methods = self.methods(challenge.user_id)
        options = None
        if challenge.webauthn is None:
            if "passkey" in methods:
                methods.remove("passkey")
        elif "passkey" in methods:
            options = self._webauthn.build_authentication_options(
                rp_id=challenge.webauthn[1],
                challenge=self._binding(challenge),
                passkeys=self._store.list_passkeys(challenge.user_id),
            )
        return StepUpChallenge(
            challenge_id=challenge_id,
            user_id=challenge.user_id,
            action=challenge.action,
            methods=methods,
            passkey_options=options,
            handoff=challenge.handoff,
            sso_verified=challenge.sso == "verified",
        )

    def open(self, challenge_id: str, browser_secret: str) -> StepUpChallenge:
        """Claim an app's challenge for this browser tab; the first tab to open it keeps it.

        :raises StepUpError: When the challenge is unknown, expired, not an app's, or another
            browser's.
        """
        with self._lock:
            challenge = self._live_locked(challenge_id)
            if challenge.handoff is None:
                raise StepUpError(_CHALLENGE_GONE)
            if challenge.browser_digest is None:
                challenge.browser_digest = _browser_digest(browser_secret)
            _check_browser(challenge, browser_secret)
        return self._view(challenge_id, challenge)

    def _live_locked(self, challenge_id: str) -> _Challenge:
        challenge = self._challenges.get(_key(challenge_id))
        if challenge is None or challenge.expires_mono <= time.monotonic():
            self._challenges.pop(_key(challenge_id), None)
            raise StepUpError(_CHALLENGE_GONE)
        return challenge

    @staticmethod
    def _binding(challenge: _Challenge) -> bytes:
        return step_up_binding(
            user_id=challenge.user_id, action=challenge.action, nonce=challenge.nonce
        )

    # ── OIDC round trip ───────────────────────────────────────────

    def start_sso(self, challenge_id: str, browser_secret: str | None) -> str:
        """Let the browser that holds *challenge_id* leave for the identity provider.

        :returns: The app path to bring the browser back to, which carries the challenge id.
        :raises StepUpError: When the challenge is unknown, expired, already signed in for, or
            another browser's.
        """
        with self._lock:
            challenge = self._live_locked(challenge_id)
            _check_browser(challenge, browser_secret)
            if challenge.sso == "verified":
                raise StepUpError("Re-authentication request was already used")
            if challenge.sso is None:
                challenge.sso = "started"
                challenge.expires_mono = time.monotonic() + SSO_ROUND_TRIP_SECONDS
            if challenge.handoff is not None:
                return f"{REAUTH_PAGE_PATH}?{urlencode({'challenge': challenge_id})}"
            path = _WEB_RETURN_PATHS[challenge.action.purpose]
            return f"{path}?{urlencode({'reauth': challenge_id})}"

    def record_sso(
        self,
        challenge_id: str,
        *,
        identity: str,
        auth_time: int | None,
        browser_secret: str | None,
    ) -> None:
        """Mark *challenge_id* verified by a fresh OIDC login of *identity* at *auth_time*.

        :raises StepUpError: when the challenge is unknown, expired, not at the provider or
            already verified, *identity* is not its user, or *auth_time* is missing or
            predates the challenge (the provider reused an older session).
        """
        with self._lock:
            challenge = self._live_locked(challenge_id)
            if challenge.sso != "started":
                raise StepUpError("Re-authentication request was already used")
            _check_browser(challenge, browser_secret)
            if not hmac.compare_digest(challenge.user_id.encode(), identity.encode()):
                # A different identity signed in: never let it satisfy another user's
                # pending action. Burn the challenge.
                self._challenges.pop(_key(challenge_id), None)
                raise StepUpError("Re-authenticated as a different user")
            if auth_time is None:
                raise StepUpError("Identity provider did not report when the user authenticated")
            if (
                auth_time < challenge.issued_at - AUTH_TIME_SKEW_SECONDS
                or auth_time > self._clock() + _AUTH_TIME_MAX_AHEAD_SECONDS
            ):
                raise StepUpError("Identity provider did not re-authenticate the user")
            challenge.sso = "verified"
            challenge.expires_mono = time.monotonic() + PROOF_TTL_SECONDS

    # ── Proof ─────────────────────────────────────────────────────

    def finish(
        self,
        challenge_id: str,
        *,
        user_id: str | None,
        browser_secret: str | None,
        credential: dict[str, Any] | None = None,
        password: str | None = None,
    ) -> FinishedStepUp:
        """Verify one fresh authentication for *challenge_id*, spend it, and issue the proof.

        Takes a passkey *credential* or the account *password*; with neither, the challenge
        must have been verified by an OIDC login. A wrong password leaves the challenge open
        for another try within its lifetime and the rate limit; anything else uses it up.

        :param user_id: The signed-in caller. Only a tab an app opened may have none.
        :raises StepUpError: When the authentication, the caller or the challenge is not valid.
        """
        if credential is not None and password is not None:
            raise StepUpError("Send a passkey or a password, not both")
        with self._lock:
            challenge = self._live_locked(challenge_id)
            self._check_caller(challenge, user_id, browser_secret)
            if (credential is None and password is None) != (challenge.sso == "verified"):
                raise StepUpError(
                    "Re-authentication has not completed"
                    if challenge.sso != "verified"
                    else "Re-authentication request was already used"
                )
            if challenge.sso == "started":
                raise StepUpError("Re-authentication continues at the identity provider")
            if password is None:
                self._challenges.pop(_key(challenge_id))
        method: StepUpMethod
        if credential is not None:
            method, proof_id = "passkey", self._check_passkey(challenge, credential)
        elif password is not None:
            self._check_password(challenge.user_id, password)
            with self._lock:
                # Checked outside the lock, so another attempt may have spent the challenge.
                if self._live_locked(challenge_id) is not challenge:
                    raise StepUpError(_CHALLENGE_GONE)
                self._challenges.pop(_key(challenge_id))
            method, proof_id = "password", STEP_UP_PASSWORD_PROOF_ID
        else:
            method, proof_id = "oidc", STEP_UP_OIDC_PROOF_ID
        proof = StepUpProof(
            user_id=challenge.user_id,
            nonce=challenge.nonce,
            binding=self._binding(challenge),
            method=method,
            proof_id=proof_id,
            # An OIDC challenge already counts down from the login.
            expires_mono=(
                challenge.expires_mono
                if method == "oidc"
                else time.monotonic() + PROOF_TTL_SECONDS
            ),
        )
        if challenge.handoff is None:
            return FinishedStepUp(proof=self._issue(proof))
        code = self._handoffs.issue(proof, challenge.handoff.code_challenge)
        separator = "&" if "?" in challenge.handoff.redirect_uri else "?"
        return FinishedStepUp(
            redirect_url=f"{challenge.handoff.redirect_uri}{separator}{urlencode({'code': code})}"
        )

    @staticmethod
    def _check_caller(
        challenge: _Challenge, user_id: str | None, browser_secret: str | None
    ) -> None:
        if challenge.handoff is None and challenge.user_id != user_id:
            raise StepUpError("Re-authentication was requested by a different user")
        if challenge.handoff is not None or challenge.sso is not None:
            _check_browser(challenge, browser_secret)

    def _check_passkey(self, challenge: _Challenge, credential: dict[str, Any]) -> str:
        """Verify that one of the user's passkeys signed the challenge; return its id."""
        self.require_passkeys_allowed()
        if challenge.webauthn is None:
            raise StepUpError("Passkeys do not work on this address")
        credential_id = credential.get("id")
        passkey = (
            self._store.get_passkey_by_credential_id(challenge.user_id, credential_id)
            if isinstance(credential_id, str)
            else None
        )
        if passkey is None:
            raise StepUpError("Passkey is not enrolled for this user")
        origin, rp_id = challenge.webauthn
        try:
            verified = self._webauthn.verify_authentication(
                credential=credential,
                expected_challenge=self._binding(challenge),
                expected_rp_id=rp_id,
                expected_origin=origin,
                passkey=passkey,
            )
        except WebAuthnError as exc:
            raise StepUpError(str(exc)) from exc
        if not self._store.record_passkey_use(
            passkey.id,
            challenge.user_id,
            new_sign_count=verified.new_sign_count,
            now=int(self._clock()),
        ):
            raise StepUpError("Passkey was used elsewhere at the same time")
        return passkey.id

    def _check_password(self, user_id: str, password: str) -> None:
        with self._lock:
            # Counted before the slow check, so parallel guesses can't slip past the limit.
            if not self._password_attempts.allow(user_id, time.monotonic()):
                raise StepUpRateLimitedError("Too many attempts. Try again in a few minutes.")
        password_hash = self.password_hash_for(user_id)
        if password_hash is None:
            raise StepUpError("This account has no password to re-authenticate with")
        try:
            verify_password(password, password_hash)
        except InvalidPasswordError as exc:
            raise StepUpError("Incorrect account password") from exc
        with self._lock:
            self._password_attempts.reset(user_id)

    def _issue(self, proof: StepUpProof) -> str:
        token = f"proof_{secrets.token_urlsafe(32)}"
        with self._lock:
            _make_room(self._proofs, time.monotonic())
            self._proofs[_key(token)] = proof
        return token

    def exchange(self, code: str, code_verifier: str | None, *, user_id: str) -> str:
        """Trade the one-time code a browser tab sent the app for the proof it stands for.

        The proof keeps the deadline set when the user authenticated.

        :raises StepUpError: When the code is unknown, used or expired, *code_verifier* is not
            the one behind the app's PKCE challenge, or the app is signed in as someone else.
        """
        proof = self._handoffs.redeem(code, code_verifier)
        if proof is None or proof.user_id != user_id or proof.expires_mono <= time.monotonic():
            raise StepUpError("Re-authentication code is invalid or expired")
        return self._issue(proof)

    def consume(self, token: str, *, user_id: str, action: StepUpAction) -> StepUpProof:
        """Spend a proof on exactly this user's *action*.

        The pop is atomic and comes first: of two concurrent uses one fails, and a proof
        tried on the wrong user, approval, command or option is used up.

        :raises StepUpError: When the proof is unknown, used, expired or for something else.
        """
        with self._lock:
            proof = self._proofs.pop(_key(token), None)
        if proof is None or proof.expires_mono <= time.monotonic():
            raise StepUpError("Re-authentication is missing or expired")
        expected = step_up_binding(user_id=user_id, action=action, nonce=proof.nonce)
        if not hmac.compare_digest(proof.binding, expected):
            raise StepUpError("Re-authentication was for a different user, action or options")
        return proof


_CHALLENGE_GONE = "Re-authentication request is missing or expired"


def _check_browser(challenge: _Challenge, browser_secret: str | None) -> None:
    digest = _browser_digest(browser_secret)
    if (
        digest is None
        or challenge.browser_digest is None
        or not hmac.compare_digest(challenge.browser_digest, digest)
    ):
        raise StepUpError("Re-authentication was started in a different browser")


def _make_room(pending: dict[bytes, Any], now: float) -> None:
    """Drop expired entries, then the oldest ones while *pending* is full."""
    for key in [k for k, v in pending.items() if v.expires_mono <= now]:
        del pending[key]
    while len(pending) >= _MAX_PENDING:
        del pending[next(iter(pending))]
