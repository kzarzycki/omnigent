"""User management and host-broker routes for per-user harness credentials.

Spike router demonstrating how Omnigent's existing launch-token broker pattern
(``omnigent/server/routes/host_credentials.py``) extends to per-user harness
subscriptions (``claude``, ``codex``, ``antigravity``) and provider API keys:

- **User endpoints** (authenticated via :func:`require_user`):
  - ``GET /credentials/harnesses`` — non-secret status across harnesses + API keys
  - ``PUT /credentials/harnesses/{harness}`` — encrypt & store subscription login
  - ``DELETE /credentials/harnesses/{harness}`` — immediate revocation
  - ``PUT /credentials/api-keys/{family}`` — encrypt & store API key
  - ``DELETE /credentials/api-keys/{family}`` — revoke API key
- **Host broker endpoints** (authenticated via ``X-Omnigent-Host-Token``):
  - ``GET /hosts/{host_id}/credentials/harness/{harness}`` — vend access-token-only
    payload (or lease-gated full payload when ``include_refresh=true``)
  - ``PUT /hosts/{host_id}/credentials/harness/{harness}`` — CAS refresh write-back
  - ``GET /hosts/{host_id}/credentials/apikey/{family}`` — vend API key

See ``designs/PER_USER_HARNESS_CREDENTIALS.md`` (spike for issue #2230).
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field

from omnigent.connections.harness import (
    SUPPORTED_API_KEY_PROVIDERS,
    SUPPORTED_SUBSCRIPTION_HARNESSES,
    CredentialConflictError,
    HarnessCredentialError,
    HarnessCredentialStore,
)
from omnigent.server.auth import RESERVED_USER_LOCAL, AuthProvider
from omnigent.server.routes._auth_helpers import require_user
from omnigent.stores.credential_store.secret_cipher import SecretTooLargeError
from omnigent.stores.host_store import HostStore

_logger = logging.getLogger(__name__)


class SubscriptionUpsertBody(BaseModel):
    payload: dict[str, Any] = Field(..., description="Harness credential JSON payload.")


class RefreshWriteBackBody(BaseModel):
    expected_version: int = Field(..., ge=1)
    payload: dict[str, Any] = Field(..., description="Refreshed harness credential JSON payload.")


class ApiKeyUpsertBody(BaseModel):
    api_key: str = Field(..., min_length=1)
    base_url: str | None = None


def create_harness_credentials_router(
    credential_store: HarnessCredentialStore,
    host_store: HostStore,
    *,
    auth_provider: AuthProvider | None = None,
) -> APIRouter:
    """Build user-management and host-broker routes for per-user harness credentials."""
    router = APIRouter()

    def _current_user(request: Request) -> str:
        user_id = require_user(request, auth_provider)
        return user_id if user_id is not None else RESERVED_USER_LOCAL

    async def _authenticate_host(host_id: str, host_token: str | None) -> Any:
        if not host_token:
            raise HTTPException(status_code=401, detail="missing host token")
        managed = await asyncio.to_thread(host_store.resolve_launch_token, host_id, host_token)
        if managed is None:
            raise HTTPException(status_code=401, detail="unauthenticated")
        return managed

    @router.get("/credentials/harnesses")
    async def list_harness_credentials(request: Request, response: Response) -> dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"
        user_id = _current_user(request)
        return await asyncio.to_thread(credential_store.list_status, user_id)

    @router.put("/credentials/harnesses/{harness}")
    async def upsert_harness_credential(
        harness: str,
        body: SubscriptionUpsertBody,
        request: Request,
        response: Response,
    ) -> dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"
        if harness not in SUPPORTED_SUBSCRIPTION_HARNESSES:
            raise HTTPException(status_code=404, detail="unknown harness")
        user_id = _current_user(request)
        try:
            stored = await asyncio.to_thread(
                credential_store.upsert_subscription, user_id, harness, body.payload
            )
        except (HarnessCredentialError, SecretTooLargeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        return stored.status_dict()

    @router.delete("/credentials/harnesses/{harness}")
    async def delete_harness_credential(
        harness: str,
        request: Request,
        response: Response,
    ) -> dict[str, bool]:
        response.headers["Cache-Control"] = "no-store"
        if harness not in SUPPORTED_SUBSCRIPTION_HARNESSES:
            raise HTTPException(status_code=404, detail="unknown harness")
        user_id = _current_user(request)
        removed = await asyncio.to_thread(credential_store.delete_subscription, user_id, harness)
        return {"revoked": removed}

    @router.put("/credentials/api-keys/{family}")
    async def upsert_api_key_credential(
        family: str,
        body: ApiKeyUpsertBody,
        request: Request,
        response: Response,
    ) -> dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"
        if family not in SUPPORTED_API_KEY_PROVIDERS:
            raise HTTPException(status_code=404, detail="unknown provider family")
        user_id = _current_user(request)
        try:
            stored = await asyncio.to_thread(
                credential_store.upsert_api_key,
                user_id,
                family,
                body.api_key,
                base_url=body.base_url,
            )
        except (HarnessCredentialError, SecretTooLargeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        return stored.status_dict()

    @router.delete("/credentials/api-keys/{family}")
    async def delete_api_key_credential(
        family: str,
        request: Request,
        response: Response,
    ) -> dict[str, bool]:
        response.headers["Cache-Control"] = "no-store"
        if family not in SUPPORTED_API_KEY_PROVIDERS:
            raise HTTPException(status_code=404, detail="unknown provider family")
        user_id = _current_user(request)
        removed = await asyncio.to_thread(credential_store.delete_api_key, user_id, family)
        return {"revoked": removed}

    @router.get("/hosts/{host_id}/credentials/harness/{harness}")
    async def vend_harness_credential(
        host_id: str,
        harness: str,
        response: Response,
        include_refresh: bool = Query(default=False),
        x_omnigent_host_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """Vend the host owner's harness credential (access-token-only by default)."""
        response.headers["Cache-Control"] = "no-store"
        managed = await _authenticate_host(host_id, x_omnigent_host_token)
        if harness not in SUPPORTED_SUBSCRIPTION_HARNESSES:
            raise HTTPException(status_code=404, detail="unknown harness")

        lease_granted = False
        if include_refresh:
            entry = await asyncio.to_thread(
                credential_store.acquire_refresh_lease,
                managed.user_id,
                harness,
                host_id=host_id,
            )
            if entry is not None and entry.payload is not None:
                lease_granted = True
            else:
                entry = await asyncio.to_thread(
                    credential_store.get_subscription,
                    managed.user_id,
                    harness,
                    with_secret=True,
                    reader_only=True,
                )
        else:
            entry = await asyncio.to_thread(
                credential_store.get_subscription,
                managed.user_id,
                harness,
                with_secret=True,
                reader_only=True,
            )

        if entry is None or entry.payload is None:
            return {"connected": False}
        return {
            "connected": True,
            "owner": managed.user_id,
            "harness": harness,
            "version": entry.version,
            "access_expires_at": entry.access_expires_at,
            "lease_granted": lease_granted,
            "payload": entry.payload,
        }

    @router.put("/hosts/{host_id}/credentials/harness/{harness}")
    async def write_back_harness_credential(
        host_id: str,
        harness: str,
        body: RefreshWriteBackBody,
        response: Response,
        x_omnigent_host_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """Accept a CAS-guarded refreshed OAuth token write-back from the owner's host."""
        response.headers["Cache-Control"] = "no-store"
        managed = await _authenticate_host(host_id, x_omnigent_host_token)
        if harness not in SUPPORTED_SUBSCRIPTION_HARNESSES:
            raise HTTPException(status_code=404, detail="unknown harness")
        try:
            updated = await asyncio.to_thread(
                credential_store.cas_update_subscription,
                managed.user_id,
                harness,
                expected_version=body.expected_version,
                payload=body.payload,
                host_id=host_id,
            )
        except HarnessCredentialError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        except CredentialConflictError as exc:
            raise HTTPException(
                status_code=409,
                detail={"message": str(exc), "current_version": exc.current_version},
            ) from None
        return {
            "updated": True,
            "harness": harness,
            "version": updated.version,
            "access_expires_at": updated.access_expires_at,
        }

    @router.get("/hosts/{host_id}/credentials/apikey/{family}")
    async def vend_api_key_credential(
        host_id: str,
        family: str,
        response: Response,
        x_omnigent_host_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """Vend the host owner's provider API key."""
        response.headers["Cache-Control"] = "no-store"
        managed = await _authenticate_host(host_id, x_omnigent_host_token)
        if family not in SUPPORTED_API_KEY_PROVIDERS:
            raise HTTPException(status_code=404, detail="unknown provider family")
        entry = await asyncio.to_thread(
            credential_store.get_api_key, managed.user_id, family, with_secret=True
        )
        if entry is None or not entry.api_key:
            return {"connected": False}
        return {
            "connected": True,
            "owner": managed.user_id,
            "family": family,
            "version": entry.version,
            "api_key": entry.api_key,
            "base_url": entry.base_url,
        }

    return router
