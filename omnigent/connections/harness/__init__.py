"""Per-user harness subscription & API-key credential façade over ``CredentialStore``.

Stores per-user subscription logins (``provider="harness:<name>"``) and
provider API keys (``provider="apikey:<family>"``) in Omnigent's existing
``connections`` table with zero schema changes, encrypted under the deployment's
:class:`~omnigent.stores.credential_store.secret_cipher.SecretCipher`.

Provider-agnostic across all dynamic execution host backends (Kubernetes,
Docker/Compose, burst VMs, cloud sandboxes, and warm pools). Three security
and concurrency properties are enforced at this boundary:

1. **Access-token-only vending** (:func:`reader_only_payload`): strips refresh
   tokens before vending credentials to ephemeral hosts so compromised hosts
   cannot steal long-lived refresh grants and concurrent hosts cannot collide
   on rotating refresh tokens.
2. **Single-writer refresh lease** (:meth:`HarnessCredentialStore.acquire_refresh_lease`):
   when a provider relies on CLI-side refresh (e.g. an opaque vendor OAuth
   client), at most one dynamic host at a time holds an exclusive refresh lease
   for ``(user_id, harness)``.
3. **Optimistic CAS write-back** (:meth:`HarnessCredentialStore.cas_update_subscription`):
   host-side refresh write-back requires a matching monotonic ``version``,
   valid lease ownership, and non-regressing ``access_expires_at`` so stale
   hosts cannot overwrite newer credentials.

See ``designs/PER_USER_HARNESS_CREDENTIALS.md``.
"""

from __future__ import annotations

import base64
import copy
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from omnigent.db.utils import now_epoch
from omnigent.entities import ProviderConnection
from omnigent.stores.credential_store.secret_cipher import SecretCipher
from omnigent.stores.credential_store.sqlalchemy_store import CredentialStore

SUPPORTED_SUBSCRIPTION_HARNESSES: tuple[str, ...] = ("claude", "codex", "antigravity")
SUPPORTED_API_KEY_PROVIDERS: tuple[str, ...] = ("anthropic", "openai", "gemini")

_DEFAULT_LEASE_TTL_S = 120


class HarnessCredentialError(ValueError):
    """Raised when a harness credential payload fails validation."""


class CredentialConflictError(Exception):
    """Raised when a CAS write-back conflicts with a newer stored credential."""

    def __init__(self, message: str, *, current_version: int | None = None) -> None:
        super().__init__(message)
        self.current_version = current_version


@dataclass(frozen=True)
class HarnessCredential:
    """Typed view of a stored per-user harness subscription credential."""

    user_id: str
    harness: str
    account_id: str
    auth_kind: str
    version: int
    access_expires_at: int | None
    refresh_expires_at: int | None
    account_label: str | None
    has_refresh_token: bool
    refresh_lease_host_id: str | None
    refresh_lease_expires_at: int | None
    payload: dict[str, Any] | None = field(default=None, repr=False)
    created_at: int = 0
    updated_at: int = 0

    def status_dict(self) -> dict[str, Any]:
        """Return a wire-safe, non-secret status summary."""
        now = now_epoch()
        expired = self.access_expires_at is not None and self.access_expires_at <= now
        return {
            "harness": self.harness,
            "connected": True,
            "auth_kind": self.auth_kind,
            "version": self.version,
            "access_expires_at": self.access_expires_at,
            "refresh_expires_at": self.refresh_expires_at,
            "expired": expired,
            "has_refresh_token": self.has_refresh_token,
            "account_label": self.account_label,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class ApiKeyCredential:
    """Typed view of a stored per-user provider API key."""

    user_id: str
    family: str
    account_id: str
    version: int
    base_url: str | None
    key_hint: str | None
    api_key: str | None = field(default=None, repr=False)
    created_at: int = 0
    updated_at: int = 0

    def status_dict(self) -> dict[str, Any]:
        """Return a wire-safe, non-secret status summary."""
        return {
            "family": self.family,
            "connected": True,
            "version": self.version,
            "base_url": self.base_url,
            "key_hint": self.key_hint,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


def _provider_key_for_harness(harness: str) -> str:
    if harness not in SUPPORTED_SUBSCRIPTION_HARNESSES:
        raise HarnessCredentialError(
            f"Unsupported harness {harness!r}; expected one of {SUPPORTED_SUBSCRIPTION_HARNESSES}."
        )
    return f"harness:{harness}"


def _provider_key_for_api_key(family: str) -> str:
    if family not in SUPPORTED_API_KEY_PROVIDERS:
        raise HarnessCredentialError(
            f"Unsupported API key family {family!r}; "
            f"expected one of {SUPPORTED_API_KEY_PROVIDERS}."
        )
    return f"apikey:{family}"


def _coerce_epoch_seconds(raw: object) -> int | None:
    if not isinstance(raw, (int, float)) or isinstance(raw, bool):
        return None
    return int(raw // 1000) if raw > 10_000_000_000 else int(raw)


def _parse_jwt_exp(token: str) -> int | None:
    parts = token.split(".")
    if len(parts) != 3:
        return None
    try:
        padded = parts[1] + "=" * (-len(parts[1]) % 4)
        claims = json.loads(base64.urlsafe_b64decode(padded))
    except (ValueError, UnicodeDecodeError):
        return None
    exp = claims.get("exp") if isinstance(claims, dict) else None
    return int(exp) if isinstance(exp, (int, float)) and not isinstance(exp, bool) else None


def _parse_rfc3339_epoch(raw: object) -> int | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    # Python 3.11+ handles fractional seconds up to 6 digits; truncate nanoseconds (9 digits).
    if "." in text:
        head, tail = text.split(".", 1)
        tz_idx = next((i for i, ch in enumerate(tail) if ch in "Z+-"), len(tail))
        frac, tz_part = tail[:tz_idx], tail[tz_idx:]
        text = f"{head}.{frac[:6]}{tz_part}"
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return int(dt.timestamp())


def validate_and_extract_metadata(harness: str, payload: Mapping[str, Any]) -> dict[str, Any]:
    """Validate a harness credential JSON object and extract non-secret metadata.

    :raises HarnessCredentialError: When *payload* does not carry a usable credential.
    """
    if not isinstance(payload, Mapping):
        raise HarnessCredentialError("Credential payload must be a JSON object.")

    if harness == "claude":
        oauth = payload.get("claudeAiOauth")
        if not isinstance(oauth, Mapping):
            raise HarnessCredentialError("Claude payload must include 'claudeAiOauth' object.")
        access = oauth.get("accessToken")
        refresh = oauth.get("refreshToken")
        has_access = isinstance(access, str) and bool(access.strip())
        has_refresh = isinstance(refresh, str) and bool(refresh.strip())
        if not has_access and not has_refresh:
            raise HarnessCredentialError("Claude payload requires accessToken or refreshToken.")
        access_exp = _coerce_epoch_seconds(oauth.get("expiresAt"))
        refresh_exp = _coerce_epoch_seconds(oauth.get("refreshTokenExpiresAt"))
        sub_type = oauth.get("subscriptionType")
        label = str(sub_type) if isinstance(sub_type, str) and sub_type else None
        return {
            "auth_kind": "subscription",
            "access_expires_at": access_exp,
            "refresh_expires_at": refresh_exp,
            "has_refresh_token": has_refresh,
            "account_label": label,
        }

    if harness == "codex":
        tokens = payload.get("tokens")
        api_key = payload.get("OPENAI_API_KEY")
        if isinstance(tokens, Mapping):
            access = tokens.get("access_token")
            refresh = tokens.get("refresh_token")
            has_access = isinstance(access, str) and bool(access.strip())
            has_refresh = isinstance(refresh, str) and bool(refresh.strip())
            if has_access or has_refresh:
                access_exp = (
                    _parse_jwt_exp(access) if isinstance(access, str) and access.strip() else None
                )
                mode = str(payload.get("auth_mode") or "chatgpt")
                return {
                    "auth_kind": mode,
                    "access_expires_at": access_exp,
                    "refresh_expires_at": None,
                    "has_refresh_token": has_refresh,
                    "account_label": mode,
                }
        if isinstance(api_key, str) and api_key.strip():
            return {
                "auth_kind": "apikey",
                "access_expires_at": None,
                "refresh_expires_at": None,
                "has_refresh_token": False,
                "account_label": "apikey",
            }
        raise HarnessCredentialError(
            "Codex payload requires tokens.access_token/refresh_token or OPENAI_API_KEY."
        )

    if harness == "antigravity":
        nested = payload.get("token")
        source = nested if isinstance(nested, Mapping) else payload
        access = source.get("access_token")
        refresh = source.get("refresh_token")
        has_access = isinstance(access, str) and bool(access.strip())
        has_refresh = isinstance(refresh, str) and bool(refresh.strip())
        if not has_access and not has_refresh:
            raise HarnessCredentialError(
                "Antigravity payload requires token.access_token or token.refresh_token."
            )
        access_exp = _parse_rfc3339_epoch(source.get("expiry"))
        if access_exp is None:
            access_exp = _coerce_epoch_seconds(source.get("expiry_date"))
        method = payload.get("auth_method")
        label = str(method) if isinstance(method, str) and method else "oauth"
        return {
            "auth_kind": "subscription",
            "access_expires_at": access_exp,
            "refresh_expires_at": None,
            "has_refresh_token": has_refresh,
            "account_label": label,
        }

    raise HarnessCredentialError(f"Unsupported harness {harness!r}.")


def reader_only_payload(harness: str, payload: Mapping[str, Any]) -> dict[str, Any]:
    """Return a deep copy of *payload* with refresh tokens stripped for host vending.

    - ``claude``: removes ``claudeAiOauth.refreshToken`` and ``refreshTokenExpiresAt``.
    - ``codex``: sets ``tokens.refresh_token = ""`` (Codex's Rust deserializer
      requires the field to be present as a JSON string, not omitted).
    - ``antigravity``: removes ``token.refresh_token`` (and top-level ``refresh_token``).
    """
    copy_obj = copy.deepcopy(dict(payload))
    if harness == "claude":
        oauth = copy_obj.get("claudeAiOauth")
        if isinstance(oauth, dict):
            oauth.pop("refreshToken", None)
            oauth.pop("refreshTokenExpiresAt", None)
    elif harness == "codex":
        tokens = copy_obj.get("tokens")
        if isinstance(tokens, dict):
            tokens["refresh_token"] = ""
    elif harness == "antigravity":
        copy_obj.pop("refresh_token", None)
        nested = copy_obj.get("token")
        if isinstance(nested, dict):
            nested.pop("refresh_token", None)
    return copy_obj


def _key_hint(secret: str) -> str:
    trimmed = secret.strip()
    if len(trimmed) <= 8:
        return "****"
    return f"{trimmed[:4]}...{trimmed[-4:]}"


class HarnessCredentialStore:
    """Typed façade over :class:`CredentialStore` for per-user harness credentials."""

    def __init__(self, storage_location: str, secret_cipher: SecretCipher) -> None:
        self._store = CredentialStore(storage_location, secret_cipher)

    @staticmethod
    def _to_harness_entity(
        harness: str, conn: ProviderConnection, *, reader_only: bool = False
    ) -> HarnessCredential:
        meta = conn.metadata
        payload: dict[str, Any] | None = None
        if conn.secret is not None:
            payload = (
                reader_only_payload(harness, conn.secret) if reader_only else dict(conn.secret)
            )
        return HarnessCredential(
            user_id=conn.user_id,
            harness=harness,
            account_id=conn.account_id,
            auth_kind=str(meta.get("auth_kind") or "subscription"),
            version=int(meta.get("version") or 1),
            access_expires_at=meta.get("access_expires_at"),
            refresh_expires_at=meta.get("refresh_expires_at"),
            account_label=meta.get("account_label"),
            has_refresh_token=bool(meta.get("has_refresh_token", False)),
            refresh_lease_host_id=meta.get("refresh_lease_host_id"),
            refresh_lease_expires_at=meta.get("refresh_lease_expires_at"),
            payload=payload,
            created_at=conn.created_at,
            updated_at=conn.updated_at,
        )

    @staticmethod
    def _to_api_key_entity(family: str, conn: ProviderConnection) -> ApiKeyCredential:
        meta = conn.metadata
        secret = conn.secret or {}
        return ApiKeyCredential(
            user_id=conn.user_id,
            family=family,
            account_id=conn.account_id,
            version=int(meta.get("version") or 1),
            base_url=meta.get("base_url"),
            key_hint=meta.get("key_hint"),
            api_key=secret.get("api_key") if conn.secret is not None else None,
            created_at=conn.created_at,
            updated_at=conn.updated_at,
        )

    def upsert_subscription(
        self,
        user_id: str,
        harness: str,
        payload: Mapping[str, Any],
        *,
        account_id: str = "",
    ) -> HarnessCredential:
        """Encrypt and persist a user's harness subscription credential."""
        provider = _provider_key_for_harness(harness)
        extracted = validate_and_extract_metadata(harness, payload)

        def _build_metadata(existing: dict[str, Any] | None) -> dict[str, Any]:
            next_version = int(existing.get("version", 0)) + 1 if existing is not None else 1
            return {
                **extracted,
                "version": next_version,
                "refresh_lease_host_id": None,
                "refresh_lease_expires_at": None,
            }

        conn = self._store.upsert_with_metadata_fn(
            user_id,
            provider,
            secret=dict(payload),
            build_metadata=_build_metadata,
            account_id=account_id,
        )
        return self._to_harness_entity(harness, conn)

    def get_subscription(
        self,
        user_id: str,
        harness: str,
        *,
        with_secret: bool = False,
        reader_only: bool = True,
        account_id: str = "",
    ) -> HarnessCredential | None:
        """Load a user's harness credential (defaulting to non-secret or reader-only)."""
        provider = _provider_key_for_harness(harness)
        conn = self._store.get(user_id, provider, account_id=account_id, with_secret=with_secret)
        if conn is None:
            return None
        return self._to_harness_entity(harness, conn, reader_only=reader_only)

    def acquire_refresh_lease(
        self,
        user_id: str,
        harness: str,
        *,
        host_id: str,
        ttl_s: int = _DEFAULT_LEASE_TTL_S,
        account_id: str = "",
    ) -> HarnessCredential | None:
        """Grant a single-writer refresh lease to *host_id* and return the full credential.

        Atomically acquires (or renews) the lease inside a single write
        transaction without re-encrypting the secret. Returns ``None`` when no
        credential exists, the ciphertext is unreadable, or a *different* host
        holds an unexpired lease (caller should fall back to access-token-only
        vending and re-poll after the lease expires).
        """
        if not host_id or not host_id.strip():
            raise HarnessCredentialError("host_id must not be empty.")
        provider = _provider_key_for_harness(harness)
        # Verify the row exists and decrypts before claiming a lease so corrupt
        # rows never acquire dangling leases.
        probe = self._store.get(user_id, provider, account_id=account_id, with_secret=True)
        if probe is None or probe.secret is None:
            return None

        now = now_epoch()
        lease_ttl = max(1, int(ttl_s))

        def _claim(existing: dict[str, Any]) -> dict[str, Any] | None:
            lease_host = existing.get("refresh_lease_host_id")
            lease_exp = existing.get("refresh_lease_expires_at")
            if (
                lease_host
                and lease_host != host_id
                and isinstance(lease_exp, int)
                and lease_exp > now
            ):
                return None
            patched = dict(existing)
            patched["refresh_lease_host_id"] = host_id
            patched["refresh_lease_expires_at"] = now + lease_ttl
            return patched

        leased = self._store.update_metadata_if(
            user_id,
            provider,
            patch_metadata=_claim,
            account_id=account_id,
            operation="acquire_refresh_lease",
        )
        if leased is None:
            return None
        refreshed_conn = self._store.get(
            user_id, provider, account_id=account_id, with_secret=True
        )
        if refreshed_conn is None or refreshed_conn.secret is None:
            return None
        return self._to_harness_entity(harness, refreshed_conn, reader_only=False)

    def cas_update_subscription(
        self,
        user_id: str,
        harness: str,
        *,
        expected_version: int,
        payload: Mapping[str, Any],
        host_id: str | None = None,
        account_id: str = "",
    ) -> HarnessCredential:
        """Persist a refreshed credential from a host using atomic CAS + expiry monotonicity.

        :raises CredentialConflictError: On version mismatch, lease ownership violation,
            missing row, or backwards ``access_expires_at``.
        """
        provider = _provider_key_for_harness(harness)
        extracted = validate_and_extract_metadata(harness, payload)
        now = now_epoch()

        def _validate_and_build(existing: dict[str, Any]) -> dict[str, Any]:
            current_version = int(existing.get("version") or 1)
            if current_version != expected_version:
                raise CredentialConflictError(
                    f"Version conflict: expected {expected_version}, "
                    f"current is {current_version}.",
                    current_version=current_version,
                )
            lease_host = existing.get("refresh_lease_host_id")
            lease_exp = existing.get("refresh_lease_expires_at")
            if (
                host_id is not None
                and lease_host
                and lease_host != host_id
                and isinstance(lease_exp, int)
                and lease_exp > now
            ):
                raise CredentialConflictError(
                    "Refresh lease is currently held by another host.",
                    current_version=current_version,
                )
            prev_exp = existing.get("access_expires_at")
            new_exp = extracted.get("access_expires_at")
            if isinstance(prev_exp, int) and isinstance(new_exp, int) and new_exp < prev_exp:
                raise CredentialConflictError(
                    "Refreshed token expiry regressed behind the stored token.",
                    current_version=current_version,
                )
            return {
                **extracted,
                "version": current_version + 1,
                "last_refresh_at": now,
                "refresh_lease_host_id": None,
                "refresh_lease_expires_at": None,
            }

        updated = self._store.cas_update_secret(
            user_id,
            provider,
            secret=dict(payload),
            validate_and_build_metadata=_validate_and_build,
            account_id=account_id,
            operation="cas_update_subscription",
        )
        if updated is None:
            raise CredentialConflictError("Credential was revoked or not found.")
        return self._to_harness_entity(harness, updated)

    def delete_subscription(self, user_id: str, harness: str, *, account_id: str = "") -> bool:
        """Revoke and delete a user's stored harness credential."""
        return self._store.delete(
            user_id, _provider_key_for_harness(harness), account_id=account_id
        )

    def upsert_api_key(
        self,
        user_id: str,
        family: str,
        api_key: str,
        *,
        base_url: str | None = None,
        account_id: str = "",
    ) -> ApiKeyCredential:
        """Encrypt and persist a user's provider API key (extensible alongside subscriptions)."""
        provider = _provider_key_for_api_key(family)
        cleaned = api_key.strip()
        if not cleaned:
            raise HarnessCredentialError("API key must not be empty.")
        normalized_base_url = (
            base_url.strip() if isinstance(base_url, str) and base_url.strip() else None
        )
        hint = _key_hint(cleaned)

        def _build_metadata(existing: dict[str, Any] | None) -> dict[str, Any]:
            next_version = int(existing.get("version", 0)) + 1 if existing is not None else 1
            return {
                "version": next_version,
                "base_url": normalized_base_url,
                "key_hint": hint,
            }

        conn = self._store.upsert_with_metadata_fn(
            user_id,
            provider,
            secret={"api_key": cleaned},
            build_metadata=_build_metadata,
            account_id=account_id,
        )
        return self._to_api_key_entity(family, conn)

    def get_api_key(
        self,
        user_id: str,
        family: str,
        *,
        with_secret: bool = False,
        account_id: str = "",
    ) -> ApiKeyCredential | None:
        """Load a user's provider API key (metadata-only by default)."""
        provider = _provider_key_for_api_key(family)
        conn = self._store.get(user_id, provider, account_id=account_id, with_secret=with_secret)
        if conn is None:
            return None
        return self._to_api_key_entity(family, conn)

    def delete_api_key(self, user_id: str, family: str, *, account_id: str = "") -> bool:
        """Revoke and delete a user's stored provider API key."""
        return self._store.delete(
            user_id, _provider_key_for_api_key(family), account_id=account_id
        )

    def list_status(self, user_id: str) -> dict[str, Any]:
        """Return non-secret status across all supported subscription harnesses and API keys."""
        harnesses: dict[str, dict[str, Any]] = {}
        for harness in SUPPORTED_SUBSCRIPTION_HARNESSES:
            entry = self.get_subscription(user_id, harness, with_secret=False)
            harnesses[harness] = (
                entry.status_dict()
                if entry is not None
                else {"harness": harness, "connected": False}
            )
        api_keys: dict[str, dict[str, Any]] = {}
        for family in SUPPORTED_API_KEY_PROVIDERS:
            entry = self.get_api_key(user_id, family, with_secret=False)
            api_keys[family] = (
                entry.status_dict()
                if entry is not None
                else {"family": family, "connected": False}
            )
        return {"harnesses": harnesses, "api_keys": api_keys}
