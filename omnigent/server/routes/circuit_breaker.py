"""Owner-only routes for the burn-rate circuit breaker: resume, stop, status and settings.

Only the signed-in person who owns a session may lift its fence, snooze the breaker on it, or
loosen the limits that apply to them. The session's own agent runs with its runner's
credentials, which sign in as the same owner, so every write here refuses a request that
carries one (see :func:`omnigent.server.routes._auth_helpers.require_human_caller`): a runaway
agent can never un-fence or snooze itself.
"""

from __future__ import annotations

import asyncio
import time
from typing import Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field, StrictFloat, StrictInt

from omnigent.entities import Conversation
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.auth import RESERVED_USER_LOCAL, AuthProvider
from omnigent.server.burn_rate_config import BreakerMode, clean_warn_prompt
from omnigent.server.circuit_breaker import DEFAULT_WARN_GUIDANCE, CircuitBreaker, Fence
from omnigent.server.circuit_breaker_budget import BUDGET_TTLS, BudgetError, TreeBudget
from omnigent.server.circuit_breaker_preferences import (
    SNOOZE_DURATIONS,
    BreakerPreferences,
    PreferenceError,
    parse_overrides,
    thresholds_json,
    validate_preferences,
)
from omnigent.server.routes._auth_helpers import require_human_caller, require_user
from omnigent.server.session_orchestration import require_owned_session
from omnigent.stores import ConversationStore, PermissionStore
from omnigent.stores.user_settings_store import UserSettingsStore
from omnigent.util.uuid import normalize_uuid

SnoozeDuration = Literal["30m", "2h", "session"]
_OverrideValue = StrictInt | StrictFloat | Literal["off"] | None


BudgetTtl = Literal["30m", "2h", "8h", "24h"]


class BudgetRequest(BaseModel):
    """A tree budget the owner approves: exactly one of ``limit_usd``, ``multiplier``, ``exempt``.

    :param limit_usd: The session-scope USD limit for the tree, above the server's.
    :param multiplier: The same as a multiple of the limit that applies now, e.g. ``3``.
    :param exempt: Exempt the tree from every session-scope limit.
    :param ttl: How long the budget lasts (at most 24 hours).
    """

    model_config = ConfigDict(extra="forbid")

    limit_usd: StrictInt | StrictFloat | None = Field(default=None, gt=0)
    multiplier: StrictInt | StrictFloat | None = Field(default=None, gt=1)
    exempt: bool = False
    ttl: BudgetTtl = "2h"


class ResumeRequest(BaseModel):
    """Body for ``POST /v1/circuit-breaker/trips/{trip_id}/resume``.

    :param snooze_duration: How long the breaker ignores new trips on the session afterwards:
        ``"30m"``, ``"2h"`` or ``"session"`` (until the session is deleted, at most 7 days).
    :param budget: Instead of a snooze, approve a higher budget for the tree and resume under
        it. A snooze is not applied then, so the budget's limit is what governs.
    """

    model_config = ConfigDict(extra="forbid")

    snooze_duration: SnoozeDuration = "30m"
    budget: BudgetRequest | None = None


class BudgetView(BaseModel):
    """An approved tree budget as the routes show it."""

    trip_id: str
    session_title: str | None = None
    limit_usd: float | None
    exempt: bool
    granted_by: str
    granted_at: float
    expires_at: float
    description: str


class TripActionResponse(BaseModel):
    """Result of resuming, stopping or un-snoozing a trip.

    :param trip_id: The root session the action applied to.
    :param lifted: Whether a fence was lifted (resume) or a stop was issued (stop).
    :param snoozed_until: Epoch second the snooze ends, or ``None`` when there is none.
    """

    trip_id: str
    lifted: bool
    snoozed_until: float | None = None
    budget: BudgetView | None = None


class TripView(BaseModel):
    """A fenced session as the status route lists it."""

    trip_id: str
    session_title: str | None = None
    scope: Literal["session", "user"]
    signal: str
    reason: str
    value: float
    threshold: float
    window_seconds: float
    tripped_at: float
    expires_at: float


class SnoozeView(BaseModel):
    """An active snooze as the status route lists it."""

    trip_id: str
    session_title: str | None = None
    until: float


class ThresholdsView(BaseModel):
    """The limits of both scopes; ``None`` means the signal is off."""

    session: dict[str, float | None]
    user: dict[str, float | None]


class CircuitBreakerStatus(BaseModel):
    """The caller's breaker state: fenced sessions, snoozes and the limits that apply."""

    mode: Literal["audit", "enforce"]
    ceiling: bool
    thresholds: ThresholdsView
    trips: list[TripView]
    snoozes: list[SnoozeView]
    budgets: list[BudgetView] = Field(default_factory=list)


class CircuitBreakerSettings(BaseModel):
    """The caller's tunable settings next to the server's.

    :param server_mode: The server's ``audit`` or ``enforce``.
    :param ceiling: Whether the caller may only tighten the server's limits.
    :param server: The server's limits.
    :param mode: The caller's own mode preference, or ``None`` to follow the server.
    :param overrides: The caller's own limits; an absent signal follows the server.
    :param effective: The limits and mode that apply to the caller's sessions.
    :param window_seconds: The burn-rate rolling window, in seconds, that every limit is
        measured over.
    :param warn_prompt: The caller's own warning guidance, or ``None`` to follow the server.
    :param server_warn_prompt: The server's warning guidance, or ``None`` for the built-in one.
    :param effective_warn_prompt: The guidance the caller's warnings use (caller's, else the
        server's, else the built-in default).
    :param default_warn_prompt: The built-in token-efficiency guidance.
    """

    window_seconds: int
    server_mode: Literal["audit", "enforce"]
    ceiling: bool
    server: ThresholdsView
    mode: Literal["audit", "enforce"] | None
    overrides: dict[str, dict[str, float | None]]
    effective: ThresholdsView
    effective_mode: Literal["audit", "enforce"]
    warn_prompt: str | None = None
    server_warn_prompt: str | None = None
    effective_warn_prompt: str = DEFAULT_WARN_GUIDANCE
    default_warn_prompt: str = DEFAULT_WARN_GUIDANCE


class CircuitBreakerSettingsRequest(BaseModel):
    """Body for ``PUT /v1/settings/circuit-breaker``; it replaces the caller's mode and limits.

    :param mode: ``"audit"`` or ``"enforce"`` for the caller's own sessions; ``null`` follows
        the server.
    :param overrides: Per scope (``session``, ``user``), per signal, a positive limit or ``"off"``,
        e.g. ``{"session": {"usd": 3, "raw_tokens": "off"}}``. A signal left out follows the
        server.
    :param warn_prompt: Replaces the built-in token-efficiency guidance in the caller's in-band
        warnings (at most 1000 characters); ``null`` or blank follows the server.
    """

    model_config = ConfigDict(extra="forbid")

    mode: Literal["audit", "enforce"] | None = None
    overrides: dict[str, dict[str, _OverrideValue]] = Field(default_factory=dict)
    warn_prompt: str | None = None


def _mode(mode: BreakerMode) -> Literal["audit", "enforce"]:
    return "audit" if mode is BreakerMode.AUDIT else "enforce"


def create_circuit_breaker_router(
    *,
    conversation_store: ConversationStore,
    settings_store: UserSettingsStore | None,
    permission_store: PermissionStore | None,
    auth_provider: AuthProvider | None,
) -> APIRouter:
    """
    Build the circuit-breaker router.

    The breaker is read from ``request.app.state.circuit_breaker`` on each request; while it is
    off (``None``) every route answers 404.

    :param conversation_store: Resolves sessions and their titles.
    :param settings_store: Where the caller's preferences persist; ``None`` makes them read-only.
    :param permission_store: Confirms the caller owns a session; ``None`` when auth is off.
    :param auth_provider: Identifies the caller; ``None`` is single-user mode.
    :returns: The configured router.
    """
    router = APIRouter()

    def breaker_of(request: Request) -> CircuitBreaker:
        breaker = getattr(request.app.state, "circuit_breaker", None)
        if breaker is None:
            raise OmnigentError("The burn-rate circuit breaker is off", code=ErrorCode.NOT_FOUND)
        return breaker

    def caller(request: Request) -> str | None:
        """The signed-in user, or ``None`` in single-user mode (the local user)."""
        user = require_user(request, auth_provider)
        return None if user in (None, RESERVED_USER_LOCAL) else user

    def owned_root(trip_id: str, user: str | None) -> Conversation:
        """The caller's own root session behind a trip id; 403 for another user's session."""
        session_id = normalize_uuid(trip_id) or trip_id
        session = conversation_store.get_conversation(session_id)
        if session is None:
            raise OmnigentError("Session not found", code=ErrorCode.NOT_FOUND)
        if auth_provider is not None and permission_store is not None:
            require_owned_session(
                session.id,
                user or RESERVED_USER_LOCAL,
                conversation_store,
                permission_store,
                allow_archived=True,
            )
        root = conversation_store.get_conversation(session.root_conversation_id)
        return root or session

    def title_of(session_id: str) -> str | None:
        conv = conversation_store.get_conversation(session_id)
        return conv.title if conv is not None else None

    def trip_view(fence: Fence) -> TripView:
        return TripView(
            trip_id=fence.trip_id,
            session_title=title_of(fence.root_conversation_id),
            scope=fence.scope,
            signal=fence.signal,
            reason=fence.reason,
            value=fence.value,
            threshold=fence.threshold,
            window_seconds=fence.window_seconds,
            tripped_at=fence.tripped_at,
            expires_at=fence.expires_at,
        )

    def budget_view(budget: TreeBudget) -> BudgetView:
        return BudgetView(
            trip_id=budget.root_conversation_id,
            session_title=title_of(budget.root_conversation_id),
            limit_usd=budget.limit_usd,
            exempt=budget.exempt,
            granted_by=budget.granted_by,
            granted_at=budget.granted_at,
            expires_at=budget.expires_at,
            description=budget.describe(),
        )

    async def grant(
        breaker: CircuitBreaker, root: Conversation, user: str | None, body: BudgetRequest
    ) -> TreeBudget:
        try:
            return await breaker.grant_budget(
                root.id,
                owner=user,
                granted_by=user or RESERVED_USER_LOCAL,
                limit_usd=body.limit_usd,
                multiplier=body.multiplier,
                exempt=body.exempt,
                ttl_seconds=BUDGET_TTLS[body.ttl],
            )
        except BudgetError as exc:
            raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc

    def build_status(breaker: CircuitBreaker, user: str | None) -> CircuitBreakerStatus:
        effective = breaker.effective_for(user)
        return CircuitBreakerStatus(
            mode=_mode(effective.mode),
            ceiling=effective.ceiling,
            thresholds=ThresholdsView(
                session=thresholds_json(effective.session, "session"),
                user=thresholds_json(effective.user, "user"),
            ),
            trips=[trip_view(fence) for fence in breaker.fences_for(user)],
            snoozes=[
                SnoozeView(trip_id=root, session_title=title_of(root), until=until)
                for root, until in sorted(breaker.snoozes_for(user).items(), key=lambda i: i[1])
            ],
            budgets=[budget_view(b) for b in breaker.budgets_for(user)],
        )

    def build_settings(breaker: CircuitBreaker, user: str | None) -> CircuitBreakerSettings:
        prefs = breaker.preferences(user)
        effective = breaker.effective_for(user)
        setting = breaker.setting
        return CircuitBreakerSettings(
            window_seconds=round(setting.window_seconds),
            server_mode=_mode(setting.mode),
            ceiling=effective.ceiling,
            server=ThresholdsView(
                session=thresholds_json(setting.session, "session"),
                user=thresholds_json(setting.user, "user"),
            ),
            mode=_mode(prefs.mode) if prefs.mode is not None else None,
            overrides={scope: dict(values) for scope, values in prefs.overrides.items()},
            effective=ThresholdsView(
                session=thresholds_json(effective.session, "session"),
                user=thresholds_json(effective.user, "user"),
            ),
            effective_mode=_mode(effective.mode),
            warn_prompt=prefs.warn_prompt,
            server_warn_prompt=setting.warn_prompt,
            effective_warn_prompt=effective.warn_prompt or DEFAULT_WARN_GUIDANCE,
        )

    @router.get("/circuit-breaker/status", response_model=CircuitBreakerStatus)
    async def get_status(request: Request) -> CircuitBreakerStatus:
        """The caller's fenced sessions, active snoozes and effective thresholds."""
        breaker = breaker_of(request)
        user = caller(request)
        return await asyncio.to_thread(build_status, breaker, user)

    @router.post("/circuit-breaker/trips/{trip_id}/resume", response_model=TripActionResponse)
    async def resume_trip(
        request: Request, trip_id: str, body: ResumeRequest | None = None
    ) -> TripActionResponse:
        """Lift a session's fence and snooze new trips on it (owner only)."""
        breaker = breaker_of(request)
        user = caller(request)
        require_human_caller(request, auth_provider, action="Resuming a fenced session")
        root = await asyncio.to_thread(owned_root, trip_id, user)
        request_body = body or ResumeRequest()
        if request_body.budget is not None:
            # The budget is validated before the fence lifts, so a refused raise changes nothing.
            budget = await grant(breaker, root, user, request_body.budget)
            lifted = await breaker.resume(root.id, snooze_seconds=0.0, owner=user)
            return TripActionResponse(trip_id=root.id, lifted=lifted, budget=budget_view(budget))
        seconds = SNOOZE_DURATIONS[request_body.snooze_duration]
        lifted = await breaker.resume(root.id, snooze_seconds=seconds, owner=user)
        return TripActionResponse(
            trip_id=root.id, lifted=lifted, snoozed_until=time.time() + seconds
        )

    @router.get("/circuit-breaker/budgets/{trip_id}", response_model=BudgetView | None)
    async def get_budget(request: Request, trip_id: str) -> BudgetView | None:
        """The active budget on a session's spawn tree, or ``null``."""
        breaker = breaker_of(request)
        user = caller(request)
        root = await asyncio.to_thread(owned_root, trip_id, user)
        budget = await asyncio.to_thread(breaker.budget_for_root, root.id)
        return budget_view(budget) if budget else None

    @router.put("/circuit-breaker/budgets/{trip_id}", response_model=BudgetView)
    async def put_budget(request: Request, trip_id: str, body: BudgetRequest) -> BudgetView:
        """Approve a higher burn-rate budget for a session's spawn tree (owner only)."""
        breaker = breaker_of(request)
        user = caller(request)
        require_human_caller(request, auth_provider, action="Raising a burn-rate budget")
        root = await asyncio.to_thread(owned_root, trip_id, user)
        return budget_view(await grant(breaker, root, user, body))

    @router.delete("/circuit-breaker/budgets/{trip_id}", response_model=TripActionResponse)
    async def delete_budget(request: Request, trip_id: str) -> TripActionResponse:
        """End a spawn tree's approved budget (owner only)."""
        breaker = breaker_of(request)
        user = caller(request)
        require_human_caller(request, auth_provider, action="Revoking a burn-rate budget")
        root = await asyncio.to_thread(owned_root, trip_id, user)
        revoked = await breaker.revoke_budget(root.id, revoked_by=user or RESERVED_USER_LOCAL)
        return TripActionResponse(trip_id=root.id, lifted=revoked)

    @router.post("/circuit-breaker/trips/{trip_id}/stop", response_model=TripActionResponse)
    async def stop_trip(request: Request, trip_id: str) -> TripActionResponse:
        """Hard-stop a fenced session now, without waiting for the watchdog (owner only)."""
        breaker = breaker_of(request)
        user = caller(request)
        require_human_caller(request, auth_provider, action="Stopping a fenced session")
        root = await asyncio.to_thread(owned_root, trip_id, user)
        if not await breaker.escalate_now(root.id):
            raise OmnigentError(
                "This session is not fenced, so there is nothing to escalate",
                code=ErrorCode.CONFLICT,
            )
        return TripActionResponse(trip_id=root.id, lifted=False)

    @router.delete("/circuit-breaker/snoozes/{trip_id}", response_model=TripActionResponse)
    async def clear_snooze(request: Request, trip_id: str) -> TripActionResponse:
        """End a session's snooze so the breaker acts on it again (owner only)."""
        breaker = breaker_of(request)
        user = caller(request)
        require_human_caller(request, auth_provider, action="Clearing a breaker snooze")
        root = await asyncio.to_thread(owned_root, trip_id, user)
        cleared = await breaker.clear_snooze(root.id, owner=user)
        return TripActionResponse(trip_id=root.id, lifted=cleared)

    @router.get("/settings/circuit-breaker", response_model=CircuitBreakerSettings)
    async def get_settings(request: Request) -> CircuitBreakerSettings:
        """The caller's own limits and mode next to the server's, and what applies."""
        breaker = breaker_of(request)
        user = caller(request)
        return await asyncio.to_thread(build_settings, breaker, user)

    @router.put("/settings/circuit-breaker", response_model=CircuitBreakerSettings)
    async def put_settings(
        request: Request, body: CircuitBreakerSettingsRequest
    ) -> CircuitBreakerSettings:
        """Save the caller's limits and mode, held to the server's ceiling (owner only)."""
        breaker = breaker_of(request)
        user = caller(request)
        require_human_caller(request, auth_provider, action="Changing circuit-breaker limits")
        if settings_store is None:
            raise OmnigentError(
                "Circuit-breaker settings cannot be saved on this server",
                code=ErrorCode.NOT_FOUND,
            )
        try:
            overrides = parse_overrides(body.overrides)
            mode = BreakerMode(body.mode) if body.mode else None
            try:
                warn_prompt = clean_warn_prompt(body.warn_prompt)
            except ValueError as exc:
                raise PreferenceError(str(exc)) from exc

            def change(current: BreakerPreferences) -> BreakerPreferences:
                updated = BreakerPreferences(
                    mode=mode,
                    overrides=overrides,
                    snoozes=current.snoozes,
                    warn_prompt=warn_prompt,
                )
                return validate_preferences(breaker.setting, updated, ceiling=breaker.ceiling)

            await asyncio.to_thread(
                settings_store.update_circuit_breaker_preferences,
                change,
                user_id=user,
            )
        except PreferenceError as exc:
            raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc
        return await asyncio.to_thread(build_settings, breaker, user)

    return router


__all__ = ["create_circuit_breaker_router"]
