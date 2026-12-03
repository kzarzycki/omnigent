"""Admin controls for the server-wide burn-rate circuit breaker.

The server config's ``burn_rate_circuit_breaker`` is the baseline; an admin may layer a saved
override on it (mode, rolling window, ceiling, session and user limits) that applies to the
running breaker at once, and delete it to return to the config. Every route returns 404 where the
``burn_rate_circuit_breaker`` release feature is off, and 403 to callers who are not admins.
"""

from __future__ import annotations

import asyncio
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.auth import RESERVED_USER_LOCAL, AuthProvider, local_single_user_enabled
from omnigent.server.burn_rate_config import MAX_WINDOW_SECONDS
from omnigent.server.circuit_breaker import DEFAULT_WARN_GUIDANCE
from omnigent.server.circuit_breaker_admin import (
    MIN_WINDOW_SECONDS,
    AdminOverrideError,
    CircuitBreakerAdmin,
    config_json,
    parse_override,
)
from omnigent.server.routes._auth_helpers import require_user
from omnigent.stores import PermissionStore
from omnigent.stores.user_settings_store import UserSettingsStore

# A positive limit, or ``null`` to switch the signal off.
_Limit = Annotated[float, Field(strict=True, gt=0, allow_inf_nan=False)] | None


class AdminBreakerConfig(BaseModel):
    """One complete server-wide breaker setting.

    :param mode: ``off``, ``audit`` or ``enforce``.
    :param window_seconds: The rolling window the limits are measured over.
    :param enforce_ceiling: Whether users may only tighten the limits.
    :param session: Per session signal, a limit, or ``null`` when the signal is off.
    :param user: The same for the user signals.
    :param warn_prompt: Custom warning guidance, or ``null`` for the built-in default.
    """

    mode: Literal["off", "audit", "enforce"]
    window_seconds: float
    enforce_ceiling: bool
    session: dict[str, float | None]
    user: dict[str, float | None]
    warn_prompt: str | None = None


class AdminCircuitBreaker(BaseModel):
    """The server-wide breaker setting an admin sees.

    :param effective: What the running breaker uses now.
    :param defaults: What the server config (YAML) sets, which Reset returns to.
    :param overridden: Whether an admin's saved override is on the config.
    :param min_window_seconds: The shortest window accepted.
    :param max_window_seconds: The longest window accepted.
    :param default_warn_prompt: The built-in token-efficiency guidance, used when none is set.
    """

    effective: AdminBreakerConfig
    defaults: AdminBreakerConfig
    overridden: bool
    min_window_seconds: float
    max_window_seconds: float
    default_warn_prompt: str = DEFAULT_WARN_GUIDANCE


class SetAdminCircuitBreaker(BaseModel):
    """Body of a change; it replaces the admin's saved override.

    :param mode: The server-wide mode.
    :param window_seconds: The rolling window in seconds; ``null`` follows the config.
    :param enforce_ceiling: Users may only tighten limits; ``null`` follows the config.
    :param session: Per signal (``usd``, ``weighted_tokens``, ``raw_tokens``), a positive limit
        or ``null`` for off. A signal left out follows the config.
    :param user: The same, plus ``quota_velocity_percent``.
    :param warn_prompt: Replaces the built-in token-efficiency warning guidance (at most 1000
        characters); ``null`` or blank follows the config.
    """

    model_config = ConfigDict(extra="forbid")

    mode: Literal["off", "audit", "enforce"]
    window_seconds: float | None = Field(
        default=None, ge=MIN_WINDOW_SECONDS, le=MAX_WINDOW_SECONDS, allow_inf_nan=False
    )
    enforce_ceiling: bool | None = None
    session: dict[str, _Limit] = Field(default_factory=dict)
    user: dict[str, _Limit] = Field(default_factory=dict)
    warn_prompt: str | None = None


def create_circuit_breaker_admin_router(
    settings_store: UserSettingsStore | None,
    *,
    auth_provider: AuthProvider | None = None,
    permission_store: PermissionStore | None = None,
) -> APIRouter:
    """Build the circuit-breaker admin router (mounted under ``/v1``).

    The controller is read from ``request.app.state.circuit_breaker_admin``.

    :param settings_store: Where the override persists; ``None`` answers 404.
    :param auth_provider: Auth provider; ``None`` when auth is off.
    :param permission_store: Permission store, or ``None``. Without one, or on a local
        single-user server, the one user is the admin.
    """

    def controller_of(request: Request) -> CircuitBreakerAdmin:
        admin = getattr(request.app.state, "circuit_breaker_admin", None)
        if admin is None or not admin.feature_enabled or settings_store is None:
            raise HTTPException(status_code=404, detail="not found")
        return admin

    async def require_admin(request: Request) -> None:
        controller_of(request)
        user_id = require_user(request, auth_provider) or RESERVED_USER_LOCAL
        if permission_store is None or local_single_user_enabled():
            return
        if not await asyncio.to_thread(permission_store.is_admin, user_id):
            raise OmnigentError(
                "Admin privileges required to manage the circuit breaker",
                code=ErrorCode.FORBIDDEN,
            )

    router = APIRouter(dependencies=[Depends(require_admin)])

    def view(admin: CircuitBreakerAdmin) -> AdminCircuitBreaker:
        return AdminCircuitBreaker(
            effective=AdminBreakerConfig(
                **config_json(admin.effective, multi_user=admin.multi_user)
            ),
            defaults=AdminBreakerConfig(
                **config_json(admin.yaml_setting, multi_user=admin.multi_user)
            ),
            overridden=admin.override is not None,
            min_window_seconds=MIN_WINDOW_SECONDS,
            max_window_seconds=MAX_WINDOW_SECONDS,
        )

    async def save(request: Request, value: dict[str, Any] | None) -> AdminCircuitBreaker:
        admin = controller_of(request)
        assert settings_store is not None
        try:
            override = parse_override(value) if value is not None else None
        except AdminOverrideError as exc:
            raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc
        actor = require_user(request, auth_provider) or RESERVED_USER_LOCAL
        async with admin.write_lock:
            # The store re-checks the actor under its account lock as it writes.
            await asyncio.to_thread(
                lambda: settings_store.save_circuit_breaker_admin_override(
                    override.to_json() if override is not None else None,
                    actor=actor,
                    require_admin=permission_store is not None and not local_single_user_enabled(),
                )
            )
            admin.apply(override)
        return view(admin)

    @router.get("/admin/circuit-breaker", response_model=AdminCircuitBreaker)
    async def read_circuit_breaker(request: Request) -> AdminCircuitBreaker:
        """The effective server-wide setting, the config's defaults, and whether overridden."""
        return view(controller_of(request))

    @router.put("/admin/circuit-breaker", response_model=AdminCircuitBreaker)
    async def set_circuit_breaker_setting(
        request: Request, body: SetAdminCircuitBreaker
    ) -> AdminCircuitBreaker:
        """Save the server-wide setting over the config and apply it to the running breaker."""
        return await save(request, body.model_dump())

    @router.delete("/admin/circuit-breaker", response_model=AdminCircuitBreaker)
    async def reset_circuit_breaker_setting(request: Request) -> AdminCircuitBreaker:
        """Delete the saved override: the config's setting applies again, at once."""
        return await save(request, None)

    return router
