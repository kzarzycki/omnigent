"""Session role alias routes: bind, resolve, list, unbind, and atomic rebind."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Query, Request
from fastapi.responses import Response

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server import idle_queue, session_subscriptions
from omnigent.server.auth import (
    LEVEL_EDIT,
    LEVEL_OWNER,
    LEVEL_READ,
    RESERVED_USER_LOCAL,
    AuthProvider,
)
from omnigent.server.feature_flags import Feature
from omnigent.server.routes._auth_helpers import require_access as _require_access
from omnigent.server.routes._auth_helpers import require_user as _require_user
from omnigent.server.routes._errors import session_not_found as _session_not_found
from omnigent.server.schemas import (
    SessionRoleAliasBindRequest,
    SessionRoleAliasList,
    SessionRoleAliasObject,
    SessionRoleAliasRebindRequest,
    SessionRoleAliasRebindResponse,
)
from omnigent.stores import ConversationStore
from omnigent.stores.conversation_store import (
    MAX_SUBSCRIPTIONS_PER_SESSION,
    SessionAliasConflictError,
    SessionRoleAlias,
    SessionSupersededError,
    SubscriptionCycleError,
    SubscriptionLimitError,
    SupersessionCycleError,
)
from omnigent.stores.permission_store import PermissionStore
from omnigent.tools.builtins.session_aliases import validate_role_alias


def _alias_object(record: SessionRoleAlias) -> SessionRoleAliasObject:
    return SessionRoleAliasObject(
        alias=record.alias,
        session_id=record.session_id,
        previous_session_id=record.previous_session_id,
        created_at=record.created_at,
        updated_at=record.updated_at,
    )


def register_aliases_routes(
    router: APIRouter,
    *,
    conversation_store: ConversationStore,
    auth_provider: AuthProvider | None = None,
    permission_store: PermissionStore | None = None,
) -> None:
    """Register the session role alias routes on router."""

    def _require_enabled(request: Request) -> None:
        flags = getattr(request.app.state, "feature_flags", None)
        if flags is not None and not flags.enabled(Feature.SESSION_ROLE_ALIASES):
            raise OmnigentError("Session role aliases are disabled", code=ErrorCode.FORBIDDEN)

    def _validated_alias(raw_alias: str) -> str:
        try:
            return validate_role_alias(raw_alias)
        except ValueError as exc:
            raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from None

    async def _require_live_session(
        user_id: str | None, session_id: str, required_level: int = LEVEL_EDIT
    ) -> None:
        await _require_access(
            user_id, session_id, required_level, permission_store, conversation_store
        )
        conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        if conv is None:
            raise _session_not_found()
        if conv.archived:
            raise OmnigentError(f"Session {session_id!r} is archived.", code=ErrorCode.CONFLICT)

    @router.get("/session-aliases")
    async def list_session_role_aliases(
        request: Request,
        after: str | None = Query(
            default=None, description="Continuation key: the previous page's ``last_id``."
        ),
        limit: int = Query(default=100, ge=1, le=100),
    ) -> SessionRoleAliasList:
        """List one page of the caller's named session role aliases."""
        _require_enabled(request)
        user_id = _require_user(request, auth_provider)
        owner_id = user_id or RESERVED_USER_LOCAL
        rows = await asyncio.to_thread(
            conversation_store.list_session_role_aliases,
            owner_id,
            after=after,
            limit=limit + 1,
        )
        has_more = len(rows) > limit
        page = rows[:limit]
        return SessionRoleAliasList(
            data=[_alias_object(item) for item in page],
            last_id=page[-1].alias if page else None,
            has_more=has_more,
        )

    @router.get("/session-aliases/{alias}")
    async def resolve_session_role_alias(
        request: Request,
        alias: str,
    ) -> SessionRoleAliasObject:
        """Resolve one ``role:<slug>`` alias to its current session."""
        _require_enabled(request)
        user_id = _require_user(request, auth_provider)
        owner_id = user_id or RESERVED_USER_LOCAL
        canonical_alias = _validated_alias(alias)
        record = await asyncio.to_thread(
            conversation_store.get_session_role_alias, owner_id, canonical_alias
        )
        if record is None:
            raise OmnigentError(
                f"Session role alias {canonical_alias!r} is not bound.",
                code=ErrorCode.NOT_FOUND,
            )
        return _alias_object(record)

    @router.put("/session-aliases/{alias}")
    async def bind_session_role_alias(
        request: Request,
        alias: str,
        body: SessionRoleAliasBindRequest,
    ) -> SessionRoleAliasObject:
        """Bind or update a ``role:<slug>`` alias to ``body.session_id``."""
        _require_enabled(request)
        user_id = _require_user(request, auth_provider)
        owner_id = user_id or RESERVED_USER_LOCAL
        canonical_alias = _validated_alias(alias)
        await _require_live_session(user_id, body.session_id, LEVEL_EDIT)
        try:
            record = await asyncio.to_thread(
                conversation_store.bind_session_role_alias,
                owner_id,
                canonical_alias,
                body.session_id,
            )
        except SessionSupersededError as exc:
            raise OmnigentError(str(exc), code=ErrorCode.CONFLICT) from None
        return _alias_object(record)

    @router.delete("/session-aliases/{alias}", status_code=204)
    async def unbind_session_role_alias(
        request: Request,
        alias: str,
    ) -> Response:
        """Remove a ``role:<slug>`` alias binding. Idempotent."""
        _require_enabled(request)
        user_id = _require_user(request, auth_provider)
        owner_id = user_id or RESERVED_USER_LOCAL
        canonical_alias = _validated_alias(alias)
        await asyncio.to_thread(
            conversation_store.delete_session_role_alias, owner_id, canonical_alias
        )
        return Response(status_code=204)

    @router.post("/session-aliases/{alias}/rebind")
    async def rebind_session_role_alias(
        request: Request,
        alias: str,
        body: SessionRoleAliasRebindRequest,
    ) -> SessionRoleAliasRebindResponse:
        """Atomically rebind a ``role:<slug>`` alias to a replacement session.

        Updates ``alias -> new_session_id``, transfers active subscriptions from
        the previous holder (deduplicating), and marks the previous session
        superseded so late in-flight ``sys_session_message`` calls auto-forward.
        """
        _require_enabled(request)
        user_id = _require_user(request, auth_provider)
        owner_id = user_id or RESERVED_USER_LOCAL
        canonical_alias = _validated_alias(alias)

        existing = await asyncio.to_thread(
            conversation_store.get_session_role_alias, owner_id, canonical_alias
        )
        handover_from: str | None = None
        if existing is not None:
            if existing.session_id != body.new_session_id:
                if (
                    body.previous_session_id is not None
                    and body.previous_session_id != existing.session_id
                ):
                    raise OmnigentError(
                        f"Session role alias {canonical_alias!r} is currently bound to "
                        f"{existing.session_id!r}, not {body.previous_session_id!r}.",
                        code=ErrorCode.CONFLICT,
                    )
                handover_from = existing.session_id
        elif (
            body.previous_session_id is not None
            and body.previous_session_id != body.new_session_id
        ):
            handover_from = body.previous_session_id

        validated_targets: set[str] | None = None
        if handover_from is not None:
            # Global handover mutates supersession and transfers subscriptions:
            # require owner access on both sessions and read access on every
            # transferred target before committing.
            await _require_live_session(user_id, body.new_session_id, LEVEL_OWNER)
            old_conv = await asyncio.to_thread(conversation_store.get_conversation, handover_from)
            if old_conv is None:
                if existing is None:
                    raise _session_not_found()
            else:
                await _require_access(
                    user_id, handover_from, LEVEL_OWNER, permission_store, conversation_store
                )
            old_targets = await asyncio.to_thread(
                conversation_store.list_session_subscriptions,
                handover_from,
                limit=MAX_SUBSCRIPTIONS_PER_SESSION,
            )
            for target_id in old_targets:
                if target_id != body.new_session_id:
                    await _require_access(
                        user_id, target_id, LEVEL_READ, permission_store, conversation_store
                    )
            validated_targets = set(old_targets)
        else:
            await _require_live_session(user_id, body.new_session_id, LEVEL_EDIT)

        try:
            result = await asyncio.to_thread(
                conversation_store.rebind_session_role_alias,
                owner_id,
                canonical_alias,
                body.new_session_id,
                previous_session_id=body.previous_session_id,
                expected_previous_session_id=existing.session_id if existing is not None else None,
                expected_target_ids=validated_targets,
            )
        except (SessionAliasConflictError, SessionSupersededError, SupersessionCycleError) as exc:
            raise OmnigentError(str(exc), code=ErrorCode.CONFLICT) from None
        except SubscriptionLimitError:
            raise session_subscriptions.subscription_limit_error(body.new_session_id) from None
        except SubscriptionCycleError as cycle:
            raise OmnigentError(
                f"Transferring subscriptions to {body.new_session_id!r} could not be checked "
                "for a subscription loop: too many subscriptions to follow."
                if cycle.bounded
                else f"Transferring subscriptions to {body.new_session_id!r} would create "
                "a subscription wake loop.",
                code=ErrorCode.CONFLICT,
            ) from None

        if result.old_session_id is not None and result.superseded:
            for target_id in (
                *result.transferred_subscriptions,
                *result.deduplicated_subscriptions,
                *result.skipped_self_subscriptions,
            ):
                await idle_queue.drop_subscription_notices(
                    conversation_store, result.old_session_id, target_id
                )
            for target_id in result.transferred_subscriptions:
                await session_subscriptions.record_pending_prompts(
                    result.new_session_id, target_id
                )
        elif result.old_session_id == result.new_session_id:
            # Idempotent retry after a prior handover: replay missing pending
            # prompts only when the previous holder was superseded by this
            # session, and never drop notices from a live subscriber.
            current_alias = (
                existing
                if existing is not None and existing.session_id == result.new_session_id
                else await asyncio.to_thread(
                    conversation_store.get_session_role_alias, owner_id, canonical_alias
                )
            )
            if current_alias is not None and current_alias.previous_session_id is not None:
                supersession = await asyncio.to_thread(
                    conversation_store.get_session_supersession,
                    current_alias.previous_session_id,
                )
                if (
                    supersession is not None
                    and supersession.new_session_id == result.new_session_id
                ):
                    current_targets = await asyncio.to_thread(
                        conversation_store.list_session_subscriptions,
                        result.new_session_id,
                        limit=MAX_SUBSCRIPTIONS_PER_SESSION,
                    )
                    for target_id in current_targets:
                        await session_subscriptions.record_pending_prompts(
                            result.new_session_id, target_id
                        )

        return SessionRoleAliasRebindResponse(
            alias=result.alias,
            old_session_id=result.old_session_id,
            new_session_id=result.new_session_id,
            transferred_subscriptions=list(result.transferred_subscriptions),
            deduplicated_subscriptions=list(result.deduplicated_subscriptions),
            skipped_self_subscriptions=list(result.skipped_self_subscriptions),
            superseded=result.superseded,
            updated_at=result.updated_at,
        )
