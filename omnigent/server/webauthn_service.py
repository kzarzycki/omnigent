"""Server-side WebAuthn registration and assertion verification.

Wraps Duo Labs ``webauthn`` (py_webauthn) so no cryptographic WebAuthn parsing
or signature verification is hand-rolled. Enforces user verification (biometric
or device PIN) on every registration, approval and login assertion.

Set ``OMNIGENT_WEBAUTHN_ORIGIN`` explicitly in production rather than relying
on the request ``Origin`` header fallback. Pending challenges are held in
process memory (single server process in Stage 1); see
``docs/APPROVAL_BROKER.md``.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import webauthn
from webauthn.helpers import base64url_to_bytes, bytes_to_base64url, options_to_json
from webauthn.helpers.exceptions import (
    InvalidRegistrationResponse,
    WebAuthnException,
)
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria,
    AuthenticatorTransport,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

from omnigent.server.android_asset_links import android_apk_key_hash_origins
from omnigent.stores.approval_store import UserPasskey

WEBAUTHN_ORIGIN_ENV_VAR = "OMNIGENT_WEBAUTHN_ORIGIN"
WEBAUTHN_RP_ID_ENV_VAR = "OMNIGENT_WEBAUTHN_RP_ID"
WEBAUTHN_RP_NAME_ENV_VAR = "OMNIGENT_WEBAUTHN_RP_NAME"

_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_CHALLENGE_TTL_SECONDS = 120
_MAX_PENDING_CHALLENGES = 1024
# A login challenge also backs the browser's passkey autofill, which waits on the
# sign-in page until the user picks a passkey, so it outlives the other challenges.
_LOGIN_CHALLENGE_TTL_SECONDS = 600
# Anyone can start a login, so its pending challenges are capped, oldest dropped first.
# ponytail: a flood can push out a real login's challenge (the user retries, or uses the
# password); rate-limit the route if that is ever seen.
_MAX_PENDING_LOGINS = 10_000


class WebAuthnError(ValueError):
    """Raised when WebAuthn configuration, origin, or verification fails."""


@dataclass(frozen=True)
class VerifiedPasskeyRegistration:
    """Verified passkey credential material ready to persist."""

    credential_id_b64: str
    public_key: bytes
    sign_count: int
    aaguid: str | None
    transports: list[str]


@dataclass(frozen=True)
class VerifiedPasskeyAssertion:
    """Verified passkey assertion outcome."""

    credential_id_b64: str
    new_sign_count: int


@dataclass(frozen=True)
class _PendingRegistration:
    user_id: str
    challenge: bytes
    name: str
    rp_id: str
    origin: str
    expires_at: float


@dataclass(frozen=True)
class _PendingProofChallenge:
    user_id: str
    nonce: bytes
    challenge: bytes
    rp_id: str
    origin: str
    expires_at: float


@dataclass(frozen=True)
class _PendingLogin:
    username: str | None
    challenge: bytes
    rp_id: str
    origin: str
    expires_at: float


def _accepted_origins(origin: str) -> list[str]:
    """The page origin plus the Android apps this server vouches for."""
    return [origin, *android_apk_key_hash_origins()]


def _normalize_origin(raw: str) -> tuple[str, str]:
    """Validate and normalize *raw* into ``(origin, rp_id)`` enforcing secure contexts."""
    parsed = urlparse(raw.strip())
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if not host:
        raise WebAuthnError(f"Invalid WebAuthn origin: {raw!r}")
    if scheme == "https" or (scheme == "http" and host in _LOOPBACK_HOSTS):
        pass
    else:
        raise WebAuthnError(
            "WebAuthn requires an https:// origin (or http://localhost for local development)"
        )
    origin = f"{scheme}://{parsed.netloc}"
    return origin, host


def _allowed_transports(values: list[str]) -> list[AuthenticatorTransport] | None:
    parsed: list[AuthenticatorTransport] = []
    for item in values:
        try:
            parsed.append(AuthenticatorTransport(item))
        except ValueError:
            continue
    return parsed or None


def _credential_descriptors(passkeys: list[UserPasskey]) -> list[PublicKeyCredentialDescriptor]:
    descriptors: list[PublicKeyCredentialDescriptor] = []
    for pk in passkeys:
        try:
            cred_id = base64url_to_bytes(pk.credential_id_b64)
        except Exception:  # noqa: BLE001
            continue
        descriptors.append(
            PublicKeyCredentialDescriptor(
                id=cred_id,
                transports=_allowed_transports(pk.transports),
            )
        )
    return descriptors


class WebAuthnService:
    """Manages WebAuthn challenges and verifies passkey registrations and assertions."""

    def __init__(
        self,
        *,
        origin: str | None = None,
        rp_id: str | None = None,
        rp_name: str | None = None,
    ) -> None:
        self._configured_origin = (
            origin
            if origin is not None
            else (os.environ.get(WEBAUTHN_ORIGIN_ENV_VAR) or "").strip()
        ) or None
        self._configured_rp_id = (
            rp_id if rp_id is not None else (os.environ.get(WEBAUTHN_RP_ID_ENV_VAR) or "").strip()
        ) or None
        self._rp_name = (
            rp_name
            if rp_name is not None
            else (os.environ.get(WEBAUTHN_RP_NAME_ENV_VAR) or "").strip() or "Omnigent"
        )
        self._pending_registrations: dict[str, _PendingRegistration] = {}
        self._pending_proofs: dict[str, _PendingProofChallenge] = {}
        self._pending_logins: dict[str, _PendingLogin] = {}

    def resolve_origin_and_rp_id(
        self,
        *,
        request_origin: str | None = None,
        request_base_url: str | None = None,
    ) -> tuple[str, str]:
        """Resolve the ``(expected_origin, expected_rp_id)`` pair for a request."""
        candidate = self._configured_origin
        if not candidate:
            for env_name in ("OMNIGENT_ACCOUNTS_BASE_URL", "OMNIGENT_OIDC_REDIRECT_URI"):
                val = (os.environ.get(env_name) or "").strip()
                if val:
                    candidate = val
                    break
        if not candidate:
            candidate = (request_origin or "").strip() or (request_base_url or "").strip()
        if not candidate:
            raise WebAuthnError("Unable to determine WebAuthn origin for this server")
        origin, derived_rp_id = _normalize_origin(candidate)
        rp_id = self._configured_rp_id or derived_rp_id
        return origin, rp_id

    def _prune_expired(self, now_mono: float) -> None:
        if len(self._pending_registrations) > _MAX_PENDING_CHALLENGES:
            self._pending_registrations = {
                k: v for k, v in self._pending_registrations.items() if v.expires_at > now_mono
            }
        if len(self._pending_proofs) > _MAX_PENDING_CHALLENGES:
            self._pending_proofs = {
                k: v for k, v in self._pending_proofs.items() if v.expires_at > now_mono
            }

    # ── Passkey registration ──────────────────────────────────────

    def begin_registration(
        self,
        *,
        user_id: str,
        name: str,
        existing_passkeys: list[UserPasskey],
        origin: str,
        rp_id: str,
    ) -> tuple[str, dict[str, Any]]:
        """Create a single-use WebAuthn registration challenge and return ``(id, options)``."""
        now_mono = time.monotonic()
        self._prune_expired(now_mono)
        challenge = secrets.token_bytes(32)
        options = webauthn.generate_registration_options(
            rp_id=rp_id,
            rp_name=self._rp_name,
            user_id=user_id.encode("utf-8"),
            user_name=user_id,
            user_display_name=user_id,
            challenge=challenge,
            exclude_credentials=_credential_descriptors(existing_passkeys),
            authenticator_selection=AuthenticatorSelectionCriteria(
                # Discoverable, so the passkey can sign in without a username.
                resident_key=ResidentKeyRequirement.REQUIRED,
                user_verification=UserVerificationRequirement.REQUIRED,
            ),
        )
        challenge_id = f"reg_{secrets.token_urlsafe(24)}"
        self._pending_registrations[challenge_id] = _PendingRegistration(
            user_id=user_id,
            challenge=challenge,
            name=name,
            rp_id=rp_id,
            origin=origin,
            expires_at=now_mono + _CHALLENGE_TTL_SECONDS,
        )
        return challenge_id, json.loads(options_to_json(options))

    def finish_registration(
        self,
        *,
        challenge_id: str,
        user_id: str,
        credential: dict[str, Any],
        name_override: str | None = None,
    ) -> tuple[VerifiedPasskeyRegistration, str]:
        """Consume *challenge_id*, verify registration, and return ``(verified, name)``."""
        pending = self._pending_registrations.pop(challenge_id, None)
        if pending is None or pending.expires_at <= time.monotonic():
            raise WebAuthnError("Registration challenge is missing or expired")
        if pending.user_id != user_id:
            raise WebAuthnError("Registration challenge does not belong to this user")
        try:
            verified = webauthn.verify_registration_response(
                credential=credential,
                expected_challenge=pending.challenge,
                expected_rp_id=pending.rp_id,
                expected_origin=_accepted_origins(pending.origin),
                require_user_presence=True,
                require_user_verification=True,
            )
        except (InvalidRegistrationResponse, ValueError, KeyError, TypeError) as exc:
            raise WebAuthnError(f"Invalid passkey registration: {exc}") from exc

        raw_transports = (credential.get("response") or {}).get("transports")
        transports = (
            [str(item) for item in raw_transports if isinstance(item, str)]
            if isinstance(raw_transports, list)
            else []
        )
        aaguid = str(verified.aaguid) if getattr(verified, "aaguid", None) else None
        result = VerifiedPasskeyRegistration(
            credential_id_b64=bytes_to_base64url(verified.credential_id),
            public_key=bytes(verified.credential_public_key),
            sign_count=int(verified.sign_count),
            aaguid=aaguid,
            transports=transports,
        )
        final_name = (name_override or pending.name).strip() or "Passkey"
        return result, final_name[:128]

    # ── Existing-passkey proof (for enrolling a 2nd+ passkey) ─────

    def begin_add_passkey_proof(
        self,
        *,
        user_id: str,
        existing_passkeys: list[UserPasskey],
        origin: str,
        rp_id: str,
    ) -> tuple[str, dict[str, Any]]:
        """Issue a WebAuthn assertion challenge proving possession of an existing passkey."""
        from omnigent.server.approval_signing import derive_add_passkey_challenge

        now_mono = time.monotonic()
        self._prune_expired(now_mono)
        nonce = secrets.token_bytes(32)
        challenge = derive_add_passkey_challenge(nonce=nonce, user_id=user_id)
        options = self.build_authentication_options(
            rp_id=rp_id,
            challenge=challenge,
            passkeys=existing_passkeys,
        )
        challenge_id = f"proof_{secrets.token_urlsafe(24)}"
        self._pending_proofs[challenge_id] = _PendingProofChallenge(
            user_id=user_id,
            nonce=nonce,
            challenge=challenge,
            rp_id=rp_id,
            origin=origin,
            expires_at=now_mono + _CHALLENGE_TTL_SECONDS,
        )
        return challenge_id, options

    def verify_add_passkey_proof(
        self,
        *,
        challenge_id: str,
        user_id: str,
        credential: dict[str, Any],
        passkeys: list[UserPasskey],
    ) -> tuple[UserPasskey, VerifiedPasskeyAssertion]:
        """Consume *challenge_id* and verify an existing passkey's assertion."""
        from omnigent.server.approval_signing import derive_add_passkey_challenge

        pending = self._pending_proofs.pop(challenge_id, None)
        if pending is None or pending.expires_at <= time.monotonic():
            raise WebAuthnError("Existing-passkey proof challenge is missing or expired")
        if pending.user_id != user_id:
            raise WebAuthnError("Proof challenge does not belong to this user")

        expected_challenge = derive_add_passkey_challenge(nonce=pending.nonce, user_id=user_id)
        if expected_challenge != pending.challenge:
            raise WebAuthnError("Proof challenge binding mismatch")

        cred_id = credential.get("id") or credential.get("rawId")
        if not isinstance(cred_id, str) or not cred_id:
            raise WebAuthnError("Passkey assertion is missing credential id")
        matched = next((pk for pk in passkeys if pk.credential_id_b64 == cred_id), None)
        if matched is None:
            raise WebAuthnError("Passkey does not belong to this user")

        verified = self.verify_authentication(
            credential=credential,
            expected_challenge=expected_challenge,
            expected_rp_id=pending.rp_id,
            expected_origin=pending.origin,
            passkey=matched,
        )
        return matched, verified

    # ── Passkey login (no session yet) ────────────────────────────

    def begin_login(
        self,
        *,
        username: str | None,
        passkeys: list[UserPasskey],
        decoy_secret: bytes,
        origin: str,
        rp_id: str,
    ) -> tuple[str, dict[str, Any]]:
        """Create a single-use login challenge and return ``(id, options)``.

        :param username: The account signing in, or ``None`` to let the browser
            offer any discoverable passkey.
        :param passkeys: That account's passkeys; empty without a username.
        :param decoy_secret: Keys the made-up credential offered when *username*
            has no passkey, so the options don't tell a visitor which accounts exist.
        """
        now_mono = time.monotonic()
        while len(self._pending_logins) >= _MAX_PENDING_LOGINS:
            self._pending_logins.pop(next(iter(self._pending_logins)))
        challenge = secrets.token_bytes(32)
        options = self.build_authentication_options(
            rp_id=rp_id, challenge=challenge, passkeys=passkeys
        )
        if username is not None and not passkeys:
            decoy = hmac.digest(decoy_secret, f"passkey-login:{username}".encode(), hashlib.sha256)
            options["allowCredentials"] = [
                {
                    "id": bytes_to_base64url(decoy),
                    "type": "public-key",
                    "transports": ["internal"],
                }
            ]
        challenge_id = f"login_{secrets.token_urlsafe(24)}"
        self._pending_logins[challenge_id] = _PendingLogin(
            username=username,
            challenge=challenge,
            rp_id=rp_id,
            origin=origin,
            expires_at=now_mono + _LOGIN_CHALLENGE_TTL_SECONDS,
        )
        return challenge_id, options

    def finish_login(
        self,
        *,
        challenge_id: str,
        credential: dict[str, Any],
        find_passkey: Callable[[str], UserPasskey | None],
    ) -> tuple[UserPasskey, VerifiedPasskeyAssertion]:
        """Consume *challenge_id* and verify which enrolled passkey signed it.

        :param find_passkey: Looks a passkey up by credential id across all accounts.
        """
        pending = self._pending_logins.pop(challenge_id, None)
        if pending is None or pending.expires_at <= time.monotonic():
            raise WebAuthnError("Login challenge is missing or expired")
        cred_id = credential.get("id")
        response = credential.get("response")
        if not isinstance(cred_id, str) or not isinstance(response, dict):
            raise WebAuthnError("Malformed passkey assertion")
        passkey = find_passkey(cred_id)
        if passkey is None:
            raise WebAuthnError("Passkey is not enrolled")
        if pending.username is not None and passkey.user_id != pending.username:
            raise WebAuthnError("Passkey does not belong to this user")
        # WebAuthn §7.2 step 6: the user handle names the account the authenticator
        # signed for, and must be there when no username was asked for.
        user_handle = response.get("userHandle")
        if user_handle is None:
            if pending.username is None:
                raise WebAuthnError("Passkey assertion does not name its account")
        elif user_handle != bytes_to_base64url(passkey.user_id.encode("utf-8")):
            raise WebAuthnError("Passkey assertion names a different account")
        verified = self.verify_authentication(
            credential=credential,
            expected_challenge=pending.challenge,
            expected_rp_id=pending.rp_id,
            expected_origin=pending.origin,
            passkey=passkey,
        )
        return passkey, verified

    # ── Generic assertion helpers (used by ApprovalBroker) ────────

    def build_authentication_options(
        self,
        *,
        rp_id: str,
        challenge: bytes,
        passkeys: list[UserPasskey],
    ) -> dict[str, Any]:
        options = webauthn.generate_authentication_options(
            rp_id=rp_id,
            challenge=challenge,
            allow_credentials=_credential_descriptors(passkeys),
            user_verification=UserVerificationRequirement.REQUIRED,
        )
        return json.loads(options_to_json(options))

    def verify_authentication(
        self,
        *,
        credential: dict[str, Any],
        expected_challenge: bytes,
        expected_rp_id: str,
        expected_origin: str,
        passkey: UserPasskey,
    ) -> VerifiedPasskeyAssertion:
        try:
            verified = webauthn.verify_authentication_response(
                credential=credential,
                expected_challenge=expected_challenge,
                expected_rp_id=expected_rp_id,
                expected_origin=_accepted_origins(expected_origin),
                credential_public_key=passkey.public_key,
                credential_current_sign_count=passkey.sign_count,
                require_user_verification=True,
            )
        except (WebAuthnException, ValueError, KeyError, TypeError) as exc:
            raise WebAuthnError(f"Invalid passkey assertion: {exc}") from exc
        return VerifiedPasskeyAssertion(
            credential_id_b64=bytes_to_base64url(verified.credential_id),
            new_sign_count=int(verified.new_sign_count),
        )
