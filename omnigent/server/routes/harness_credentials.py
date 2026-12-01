"""User management and Host Credential Broker routes for per-user harness credentials.

Provider-agnostic across every dynamic host backend (Kubernetes, Docker/Compose,
burst VMs, cloud sandboxes, and warm pools). Extends Omnigent's launch-token
broker pattern (:mod:`omnigent.server.routes.host_credentials`) to per-user
harness subscriptions (``claude``, ``codex``, ``antigravity``) and provider API
keys (``anthropic``, ``openai``, ``gemini``):

- **User management endpoints** (authenticated via :func:`require_user`):
  - ``GET /credentials/harnesses`` — non-secret status across harnesses + API keys
  - ``PUT /credentials/harnesses/{kind}`` — encrypt & store a subscription login or
    (for ``anthropic``/``openai``/``gemini``) an API key; returns non-secret status
  - ``DELETE /credentials/harnesses/{kind}`` — immediate revocation
  - ``PUT /credentials/api-keys/{family}`` — encrypt & store API key
  - ``DELETE /credentials/api-keys/{family}`` — revoke API key
- **Host Credential Broker endpoints** (authenticated via ``X-Omnigent-Host-Token``):
  - ``GET /hosts/{host_id}/credentials/harness/{harness}`` — vend access-token-only
    payload (or lease-gated full payload when ``include_refresh=true`` for
    harnesses permitted for host-side CLI refresh; defaults to ``antigravity``
    only — rotating-token ``claude`` and ``codex`` are disallowed unless
    explicitly opted in via server configuration, and CLI-refreshed harnesses
    remain within the sandbox trust boundary while leased)
  - ``PUT /hosts/{host_id}/credentials/harness/{harness}`` — CAS refresh write-back
    (likewise restricted to harnesses permitted for host-side CLI refresh)
  - ``GET /hosts/{host_id}/credentials/apikey/{family}`` — vend API key

See ``designs/PER_USER_HARNESS_CREDENTIALS.md``.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable, Coroutine, Iterable, Mapping
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field
from starlette.exceptions import HTTPException as StarletteHTTPException

from omnigent.connections.harness import (
    SUPPORTED_API_KEY_PROVIDERS,
    SUPPORTED_SUBSCRIPTION_HARNESSES,
    CredentialConflictError,
    HarnessCredentialError,
    HarnessCredentialStore,
    resolve_host_refresh_harnesses,
)
from omnigent.connections.harness.refresher import REFRESHABLE_HARNESSES, HarnessTokenRefresher
from omnigent.errors import OmnigentError
from omnigent.server.auth import RESERVED_USER_LOCAL, AuthProvider
from omnigent.server.routes._auth_helpers import require_user
from omnigent.stores.credential_store.secret_cipher import SecretTooLargeError
from omnigent.stores.host_store import HostStore

_logger = logging.getLogger(__name__)


class SubscriptionUpsertBody(BaseModel):
    payload: dict[str, Any] = Field(
        ...,
        repr=False,
        description="Harness credential JSON payload.",
    )


class RefreshWriteBackBody(BaseModel):
    expected_version: int = Field(..., ge=1)
    payload: dict[str, Any] = Field(
        ...,
        repr=False,
        description="Refreshed harness credential JSON payload.",
    )


_MAX_API_KEY_CHARS = 16000
_MAX_BASE_URL_CHARS = 2048
_MAX_PAYLOAD_CHARS = 1_000_000


class ApiKeyUpsertBody(BaseModel):
    api_key: str = Field(..., min_length=1, max_length=_MAX_API_KEY_CHARS, repr=False)
    base_url: str | None = Field(default=None, max_length=_MAX_BASE_URL_CHARS)


def create_harness_credentials_router(
    credential_store: HarnessCredentialStore,
    host_store: HostStore | None = None,
    *,
    auth_provider: AuthProvider | None = None,
    host_refresh_harnesses: Iterable[str] | None = None,
    server_config: Mapping[str, Any] | None = None,
    refresher: HarnessTokenRefresher | None = None,
) -> APIRouter:
    """Build user-management and host-broker routes for per-user harness credentials."""

    def _current_user(request: Request) -> str:
        user_id = require_user(request, auth_provider)
        return user_id if user_id is not None else RESERVED_USER_LOCAL

    class _SecretSafeRoute(APIRoute):
        """Never echo request input in validation errors; authenticate before reporting them.

        FastAPI's default 422 body repeats each offending value under ``detail[].input``,
        which would reflect a submitted secret, run before the handler's auth check, and
        carry no ``Cache-Control``. Here a malformed body first requires the caller to be
        authenticated (user routes), then gets a 422 with only location/message/type.
        """

        def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
            original = super().get_route_handler()

            async def handler(request: Request) -> Response:
                try:
                    response = await original(request)
                    response.headers.setdefault("Cache-Control", "no-store")
                    return response
                except StarletteHTTPException as http_exc:
                    # ``response.headers`` set on the injected Response is dropped when a
                    # handler raises, so stamp every error response here.
                    headers = dict(http_exc.headers or {})
                    headers["Cache-Control"] = "no-store"
                    return JSONResponse(
                        status_code=http_exc.status_code,
                        content={"detail": http_exc.detail},
                        headers=headers,
                    )
                except RequestValidationError as exc:
                    if "/hosts/" not in request.url.path:  # host routes use a host token
                        try:
                            _current_user(request)
                        except OmnigentError as auth_exc:
                            return JSONResponse(
                                status_code=auth_exc.http_status,
                                content={"detail": auth_exc.message},
                                headers={"Cache-Control": "no-store"},
                            )
                    safe = [
                        {"loc": list(e.get("loc", ())), "msg": e.get("msg"), "type": e.get("type")}
                        for e in exc.errors()
                    ]
                    return JSONResponse(
                        status_code=422,
                        content={"detail": safe},
                        headers={"Cache-Control": "no-store"},
                    )

            return handler

    router = APIRouter(route_class=_SecretSafeRoute)
    allowed_host_refresh = resolve_host_refresh_harnesses(
        host_refresh_harnesses, server_config=server_config
    )
    if refresher is not None:
        # The server owns rotating-token refresh: never vend a refresh token to a host nor
        # accept host write-back for these, whatever the host-refresh config says.
        allowed_host_refresh = frozenset(allowed_host_refresh) - set(REFRESHABLE_HARNESSES)

    @router.get("/credentials/harnesses")
    async def list_harness_credentials(request: Request, response: Response) -> dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"
        user_id = _current_user(request)
        return await asyncio.to_thread(credential_store.list_status, user_id)

    @router.put("/credentials/harnesses/{kind}")
    async def upsert_harness_credential(
        kind: str,
        body: SubscriptionUpsertBody,
        request: Request,
        response: Response,
    ) -> dict[str, Any]:
        """Enroll or replace the caller's credential for *kind*.

        *kind* is a subscription harness (``claude``, ``codex``, ``antigravity``; the
        payload is the harness's own login JSON) or an API-key family (``anthropic``,
        ``openai``, ``gemini``; the payload is ``{"api_key": "...", "base_url"?: "..."}``).
        The response is the non-secret status only.
        """
        response.headers["Cache-Control"] = "no-store"
        user_id = _current_user(request)
        if len(json.dumps(body.payload, separators=(",", ":"))) > _MAX_PAYLOAD_CHARS:
            raise HTTPException(status_code=400, detail="payload is too large")
        if kind in SUPPORTED_SUBSCRIPTION_HARNESSES:
            try:
                stored = await asyncio.to_thread(
                    credential_store.upsert_subscription, user_id, kind, body.payload
                )
            except (HarnessCredentialError, SecretTooLargeError) as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from None
            return stored.status_dict()
        if kind in SUPPORTED_API_KEY_PROVIDERS:
            api_key = body.payload.get("api_key")
            base_url = body.payload.get("base_url")
            if not isinstance(api_key, str) or not api_key.strip():
                raise HTTPException(status_code=400, detail="payload.api_key is required")
            if len(api_key) > _MAX_API_KEY_CHARS:
                raise HTTPException(status_code=400, detail="payload.api_key is too long")
            if base_url is not None and not isinstance(base_url, str):
                raise HTTPException(status_code=400, detail="payload.base_url must be a string")
            if base_url is not None and len(base_url) > _MAX_BASE_URL_CHARS:
                raise HTTPException(status_code=400, detail="payload.base_url is too long")
            try:
                stored_key = await asyncio.to_thread(
                    credential_store.upsert_api_key,
                    user_id,
                    kind,
                    api_key.strip(),
                    base_url=base_url or None,
                )
            except (HarnessCredentialError, SecretTooLargeError) as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from None
            return stored_key.status_dict()
        raise HTTPException(status_code=404, detail="unknown credential kind")

    @router.delete("/credentials/harnesses/{kind}")
    async def delete_harness_credential(
        kind: str,
        request: Request,
        response: Response,
    ) -> dict[str, bool]:
        """Revoke the caller's credential for *kind*; hosts wipe it on their next sync."""
        response.headers["Cache-Control"] = "no-store"
        user_id = _current_user(request)
        if kind in SUPPORTED_SUBSCRIPTION_HARNESSES:
            removed = await asyncio.to_thread(credential_store.delete_subscription, user_id, kind)
        elif kind in SUPPORTED_API_KEY_PROVIDERS:
            removed = await asyncio.to_thread(credential_store.delete_api_key, user_id, kind)
        else:
            raise HTTPException(status_code=404, detail="unknown credential kind")
        return {"revoked": removed}

    @router.put("/credentials/api-keys/{family}")
    async def upsert_api_key_credential(
        family: str,
        body: ApiKeyUpsertBody,
        request: Request,
        response: Response,
    ) -> dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"
        user_id = _current_user(request)
        if family not in SUPPORTED_API_KEY_PROVIDERS:
            raise HTTPException(status_code=404, detail="unknown provider family")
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
        user_id = _current_user(request)
        if family not in SUPPORTED_API_KEY_PROVIDERS:
            raise HTTPException(status_code=404, detail="unknown provider family")
        removed = await asyncio.to_thread(credential_store.delete_api_key, user_id, family)
        return {"revoked": removed}

    if host_store is not None:

        async def _authenticate_host(host_id: str, host_token: str | None) -> Any:
            if not host_token:
                raise HTTPException(status_code=401, detail="missing host token")
            managed = await asyncio.to_thread(host_store.resolve_launch_token, host_id, host_token)
            if managed is None:
                raise HTTPException(status_code=401, detail="unauthenticated")
            return managed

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
            if include_refresh and harness not in allowed_host_refresh:
                raise HTTPException(
                    status_code=403,
                    detail=f"host-side refresh is not permitted for harness {harness!r}",
                )

            lease_granted = False
            try:
                if refresher is not None and not include_refresh:
                    # Near-expiry access tokens are refreshed server-side before vending, so a
                    # host never receives a token about to die. Failures are recorded on the
                    # row (needs_reauth / backoff) and the stored token is still vended.
                    await asyncio.to_thread(refresher.refresh_if_needed, managed.user_id, harness)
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
            except Exception:
                _logger.warning(
                    "harness credential resolve failed for harness %r", harness, exc_info=True
                )
                raise HTTPException(
                    status_code=503, detail="credential backend unavailable"
                ) from None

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
            if harness not in allowed_host_refresh:
                raise HTTPException(
                    status_code=403,
                    detail=f"host-side refresh is not permitted for harness {harness!r}",
                )
            try:
                updated = await asyncio.to_thread(
                    credential_store.cas_update_subscription,
                    managed.user_id,
                    harness,
                    expected_version=body.expected_version,
                    payload=body.payload,
                    host_id=host_id,
                )
            except (HarnessCredentialError, SecretTooLargeError) as exc:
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
            try:
                entry = await asyncio.to_thread(
                    credential_store.get_api_key, managed.user_id, family, with_secret=True
                )
            except Exception:
                _logger.warning(
                    "API key credential resolve failed for family %r", family, exc_info=True
                )
                raise HTTPException(
                    status_code=503, detail="credential backend unavailable"
                ) from None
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
