"""Server-side background OAuth refresh for rotating-token harness subscriptions.

``claude`` and ``codex`` use rotating refresh tokens: every refresh invalidates the
previous refresh token, so two parties refreshing the same login race and one of them is
logged out. Dynamic hosts therefore only ever receive access tokens
(:func:`~omnigent.connections.harness.reader_only_payload`), and this module keeps those
access tokens fresh from the one place that holds the refresh token: the server.

For each stored login whose access token expires within the lead time, a refresh runs as:

1. take the per-row refresh lease (``acquire_refresh_lease``) under a reserved server
   holder id, so concurrent server workers never both spend the refresh token;
2. call the provider's token endpoint;
3. persist the rotated access + refresh token with
   :meth:`~omnigent.connections.harness.HarnessCredentialStore.cas_update_subscription`
   (version CAS, lease ownership, refresh-token preservation, non-regressing expiry).

Failure handling never loops and never exposes a secret:

- ``invalid_grant`` (revoked, expired or already-rotated refresh token) marks the row
  ``needs_reauth`` and stops all further automatic attempts until the user enrolls again
  (a fresh ``upsert_subscription`` replaces the metadata, clearing the flag);
- transient errors (timeouts, 429, 5xx) release the lease and back off exponentially via
  ``next_refresh_attempt_at``.

Off by default. Enable with ``OMNIGENT_HARNESS_SERVER_REFRESH=1``. Long-lived
``claude setup-token`` credentials have no refresh token and are never refreshed.

This module is server-only: hosts must stay database-free (``omnigent/host/`` never
imports it).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

import httpx

from omnigent.connections.harness import (
    CredentialConflictError,
    HarnessCredentialError,
    HarnessCredentialStore,
)
from omnigent.db.utils import now_epoch

_logger = logging.getLogger(__name__)

SERVER_REFRESH_ENV_VAR = "OMNIGENT_HARNESS_SERVER_REFRESH"
REFRESH_LEAD_ENV_VAR = "OMNIGENT_HARNESS_REFRESH_LEAD_S"
SWEEP_INTERVAL_ENV_VAR = "OMNIGENT_HARNESS_REFRESH_SWEEP_INTERVAL_S"

#: Lease holder id the server uses; hosts hold leases under their own host ids.
SERVER_LEASE_HOLDER = "omnigent-server-refresher"

REFRESHABLE_HARNESSES: tuple[str, ...] = ("claude", "codex")

DEFAULT_LEAD_S = 900
DEFAULT_SWEEP_INTERVAL_S = 300
_LEASE_TTL_S = 60
_HTTP_TIMEOUT_S = 15.0
_BACKOFF_BASE_S = 60
_BACKOFF_MAX_S = 3600

# Public OAuth client ids of the vendor CLIs (not secrets); endpoints are overridable for
# tests and for operators behind a mirror.
_CLAUDE_CLIENT_ID = "9d1c250a-e61b-44d9-88ed-5944d1962f5e"
_CLAUDE_TOKEN_URL = "https://console.anthropic.com/v1/oauth/token"
_CODEX_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
_CODEX_TOKEN_URL = "https://auth.openai.com/oauth/token"
_TOKEN_URL_ENV = {
    "claude": "OMNIGENT_CLAUDE_OAUTH_TOKEN_URL",
    "codex": "OMNIGENT_CODEX_OAUTH_TOKEN_URL",
}

#: OAuth error codes that mean the refresh token itself is dead.
_REAUTH_ERRORS = frozenset(
    {
        "invalid_grant",
        "invalid_token",
        "unauthorized_client",
        # OpenAI Codex: the rotating refresh token was already spent / expired / revoked.
        "refresh_token_reused",
        "refresh_token_expired",
        "refresh_token_invalidated",
    }
)


def server_refresh_enabled() -> bool:
    """Whether the operator turned on server-side refresh (default: off)."""
    return (os.environ.get(SERVER_REFRESH_ENV_VAR) or "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _env_int(name: str, default: int) -> int:
    raw = (os.environ.get(name) or "").strip()
    try:
        value = int(raw) if raw else default
    except ValueError:
        return default
    return value if value > 0 else default


def refresh_lead_s() -> int:
    """Seconds before access-token expiry at which a refresh is attempted."""
    return _env_int(REFRESH_LEAD_ENV_VAR, DEFAULT_LEAD_S)


class RefreshError(Exception):
    """A refresh attempt failed. ``str()`` is secret-free; ``reauth`` means the grant is dead."""

    def __init__(self, code: str, *, reauth: bool) -> None:
        super().__init__(code)
        self.code = code
        self.reauth = reauth


@dataclass(frozen=True)
class RefreshOutcome:
    """Result of one refresh attempt. ``status`` is one of the ``STATUS_*`` values."""

    status: str
    version: int | None = None
    detail: str | None = None


STATUS_REFRESHED = "refreshed"
STATUS_FRESH = "fresh"  # not near expiry, nothing to do
STATUS_SKIPPED = "skipped"  # unsupported kind, no refresh token, backing off, or reauth needed
STATUS_BUSY = "busy"  # another holder has the lease or won the CAS
STATUS_NEEDS_REAUTH = "needs_reauth"
STATUS_FAILED = "failed"  # transient; will retry after backoff


def _token_url(harness: str) -> str:
    override = (os.environ.get(_TOKEN_URL_ENV[harness]) or "").strip()
    if override:
        return override
    return _CLAUDE_TOKEN_URL if harness == "claude" else _CODEX_TOKEN_URL


def _classify_error(resp: httpx.Response) -> RefreshError:
    """Map an error response to a secret-free :class:`RefreshError` (body is never echoed)."""
    code = ""
    try:
        body = resp.json()
    except ValueError:
        body = None
    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict):
            err = err.get("code") or err.get("type")
        if isinstance(err, str):
            code = err.strip().lower()
    if code in _REAUTH_ERRORS:
        return RefreshError(code, reauth=True)
    if resp.status_code in (400, 401) and not code:
        # A definite client-side rejection with no usable detail: the grant is unusable.
        # (403 without a code is typically a proxy/WAF edge block: transient, so not here.)
        return RefreshError(f"http_{resp.status_code}", reauth=True)
    return RefreshError(f"http_{resp.status_code}", reauth=False)


def _post_refresh(client: httpx.Client, harness: str, refresh_token: str) -> Mapping[str, Any]:
    if harness == "claude":
        body: dict[str, Any] = {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": _CLAUDE_CLIENT_ID,
        }
    else:
        body = {
            "client_id": _CODEX_CLIENT_ID,
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "scope": "openid profile email",
        }
    try:
        resp = client.post(_token_url(harness), json=body, timeout=_HTTP_TIMEOUT_S)
    except httpx.HTTPError as exc:
        raise RefreshError(type(exc).__name__, reauth=False) from None
    if resp.status_code != 200:
        raise _classify_error(resp)
    try:
        data = resp.json()
    except ValueError:
        raise RefreshError("bad_response", reauth=False) from None
    if not isinstance(data, dict) or not isinstance(data.get("access_token"), str):
        raise RefreshError("bad_response", reauth=False)
    return data


def _merge_claude(payload: Mapping[str, Any], data: Mapping[str, Any], now: int) -> dict[str, Any]:
    merged = json.loads(json.dumps(dict(payload)))
    oauth = merged.setdefault("claudeAiOauth", {})
    oauth["accessToken"] = data["access_token"]
    new_refresh = data.get("refresh_token")
    if isinstance(new_refresh, str) and new_refresh.strip():
        oauth["refreshToken"] = new_refresh
    expires_in = data.get("expires_in")
    if isinstance(expires_in, (int, float)) and not isinstance(expires_in, bool):
        oauth["expiresAt"] = (now + int(expires_in)) * 1000
    return merged


def _merge_codex(payload: Mapping[str, Any], data: Mapping[str, Any], now: int) -> dict[str, Any]:
    merged = json.loads(json.dumps(dict(payload)))
    tokens = merged.setdefault("tokens", {})
    tokens["access_token"] = data["access_token"]
    new_refresh = data.get("refresh_token")
    if isinstance(new_refresh, str) and new_refresh.strip():
        tokens["refresh_token"] = new_refresh
    id_token = data.get("id_token")
    if isinstance(id_token, str) and id_token.strip():
        tokens["id_token"] = id_token
    from datetime import UTC, datetime

    merged["last_refresh"] = datetime.fromtimestamp(now, tz=UTC).isoformat().replace("+00:00", "Z")
    return merged


def _has_refresh_token(harness: str, payload: Mapping[str, Any]) -> str | None:
    holder = payload.get("claudeAiOauth") if harness == "claude" else payload.get("tokens")
    if not isinstance(holder, Mapping):
        return None
    key = "refreshToken" if harness == "claude" else "refresh_token"
    token = holder.get(key)
    return token if isinstance(token, str) and token.strip() else None


class HarnessTokenRefresher:
    """Refreshes stored ``claude``/``codex`` OAuth logins before they expire."""

    def __init__(
        self,
        store: HarnessCredentialStore,
        *,
        client_factory: Callable[[], httpx.Client] | None = None,
        lead_s: int | None = None,
        holder_id: str = SERVER_LEASE_HOLDER,
    ) -> None:
        self._store = store
        self._client_factory = client_factory or (lambda: httpx.Client(trust_env=True))
        self._lead_s = lead_s if lead_s is not None else refresh_lead_s()
        self._holder_prefix = holder_id

    # -- decision ---------------------------------------------------------------

    def _due(self, meta: Mapping[str, Any], now: int) -> str | None:
        """Return a skip reason, or ``None`` when a refresh is due."""
        if meta.get("needs_reauth"):
            return "needs_reauth"
        if not meta.get("has_refresh_token"):
            return "no_refresh_token"
        retry_at = meta.get("next_refresh_attempt_at")
        if isinstance(retry_at, int) and not isinstance(retry_at, bool) and retry_at > now:
            return "backoff"
        exp = meta.get("access_expires_at")
        if isinstance(exp, int) and not isinstance(exp, bool) and exp - now > self._lead_s:
            return "fresh"
        return None

    def refresh_if_needed(
        self, user_id: str, harness: str, *, force: bool = False
    ) -> RefreshOutcome:
        """Refresh one user's login when within the lead time; provider errors never raise."""
        if harness not in REFRESHABLE_HARNESSES:
            return RefreshOutcome(STATUS_SKIPPED, detail="unsupported_harness")
        current = self._store.get_subscription(user_id, harness, with_secret=False)
        if current is None:
            return RefreshOutcome(STATUS_SKIPPED, detail="not_enrolled")
        meta = {
            "needs_reauth": current.needs_reauth,
            "has_refresh_token": current.has_refresh_token,
            "access_expires_at": current.access_expires_at,
            "next_refresh_attempt_at": current.next_refresh_attempt_at,
        }
        reason = None if force else self._due(meta, now_epoch())
        if force and (current.needs_reauth or not current.has_refresh_token):
            reason = "needs_reauth" if current.needs_reauth else "no_refresh_token"
        if reason == "fresh":
            return RefreshOutcome(STATUS_FRESH)
        if reason is not None:
            return RefreshOutcome(STATUS_SKIPPED, detail=reason)
        return self._refresh_locked(user_id, harness, force=force)

    # -- the refresh itself -----------------------------------------------------

    def _refresh_locked(
        self, user_id: str, harness: str, *, force: bool = False
    ) -> RefreshOutcome:
        # A unique holder per attempt: the store lease is re-entrant for the same holder id, so
        # a shared constant would let two replicas (or two concurrent calls) both "win" it.
        holder = f"{self._holder_prefix}-{uuid.uuid4().hex}"
        leased = self._store.acquire_refresh_lease(
            user_id, harness, host_id=holder, ttl_s=_LEASE_TTL_S
        )
        if leased is None or leased.payload is None:
            return RefreshOutcome(STATUS_BUSY, detail="lease_unavailable")
        # Re-check under the lease: another worker may have refreshed between our unlocked
        # read and acquiring the lease, in which case the credential is already fresh.
        if not force and self._due(
            {
                "needs_reauth": leased.needs_reauth,
                "has_refresh_token": leased.has_refresh_token,
                "access_expires_at": leased.access_expires_at,
                "next_refresh_attempt_at": leased.next_refresh_attempt_at,
            },
            now_epoch(),
        ):
            self._release(user_id, harness, holder)
            return RefreshOutcome(STATUS_FRESH)
        refresh_token = _has_refresh_token(harness, leased.payload)
        if refresh_token is None:
            self._release(user_id, harness, holder)
            return RefreshOutcome(STATUS_SKIPPED, detail="no_refresh_token")
        try:
            with self._client_factory() as client:
                data = _post_refresh(client, harness, refresh_token)
        except RefreshError as exc:
            return self._record_failure(user_id, harness, exc, holder, leased.version)
        now = now_epoch()
        merged = (
            _merge_claude(leased.payload, data, now)
            if harness == "claude"
            else _merge_codex(leased.payload, data, now)
        )
        try:
            updated = self._store.cas_update_subscription(
                user_id,
                harness,
                expected_version=leased.version,
                payload=merged,
                host_id=holder,
            )
        except CredentialConflictError:
            # Lost the race (re-enrolled, revoked or lease expired): never retry with the
            # now-stale refresh token; the next sweep re-reads the row.
            _logger.warning("harness refresh for %s lost the CAS race", harness)
            self._release(user_id, harness, holder)
            return RefreshOutcome(STATUS_BUSY, detail="cas_conflict")
        except HarnessCredentialError:
            self._release(user_id, harness, holder)
            return RefreshOutcome(STATUS_FAILED, detail="invalid_refreshed_payload")
        return RefreshOutcome(STATUS_REFRESHED, version=updated.version)

    def _release(self, user_id: str, harness: str, holder: str) -> None:
        with contextlib.suppress(Exception):
            self._store.release_refresh_lease(user_id, harness, host_id=holder)

    def _record_failure(
        self, user_id: str, harness: str, exc: RefreshError, holder: str, expected_version: int
    ) -> RefreshOutcome:
        """Persist a failure: dead grants stop for good, transient ones back off."""
        with contextlib.suppress(Exception):
            self._store.record_refresh_failure(
                user_id,
                harness,
                error=exc.code,
                reauth=exc.reauth,
                host_id=holder,
                expected_version=expected_version,
            )
        _logger.warning("harness %s refresh failed: %s (reauth=%s)", harness, exc.code, exc.reauth)
        return RefreshOutcome(
            STATUS_NEEDS_REAUTH if exc.reauth else STATUS_FAILED, detail=exc.code
        )

    # -- sweep ------------------------------------------------------------------

    def sweep(self) -> dict[str, int]:
        """Refresh every due ``claude``/``codex`` login. Returns outcome counts."""
        counts: dict[str, int] = {}
        for harness in REFRESHABLE_HARNESSES:
            for user_id in self._store.list_enrolled_user_ids(harness):
                try:
                    outcome = self.refresh_if_needed(user_id, harness)
                except Exception:
                    _logger.warning("harness %s refresh crashed", harness, exc_info=True)
                    outcome = RefreshOutcome(STATUS_FAILED, detail="exception")
                counts[outcome.status] = counts.get(outcome.status, 0) + 1
        return counts


async def run_refresh_loop(
    refresher: HarnessTokenRefresher, *, interval_s: float | None = None
) -> None:
    """Background task: sweep forever until cancelled."""
    interval = float(
        interval_s
        if interval_s is not None
        else _env_int(SWEEP_INTERVAL_ENV_VAR, DEFAULT_SWEEP_INTERVAL_S)
    )
    while True:
        try:
            counts = await asyncio.to_thread(refresher.sweep)
            if counts.get(STATUS_REFRESHED) or counts.get(STATUS_NEEDS_REAUTH):
                _logger.info("harness credential refresh sweep: %s", counts)
        except Exception:
            _logger.warning("harness credential refresh sweep failed", exc_info=True)
        await asyncio.sleep(interval)
