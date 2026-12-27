"""Session subscription routes: let one session hear another's turn ends."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Query, Request
from fastapi.responses import Response

from omnigent.db.utils import shared_read_scope
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server import (
    idle_queue,
    session_live_state,
    session_subscriptions,
    session_wait_telemetry,
)
from omnigent.server.auth import LEVEL_EDIT, LEVEL_READ, AuthProvider
from omnigent.server.permissions import (
    conversation_parent_id,
    filter_accessible_sessions,
)
from omnigent.server.routes._auth_helpers import require_access as _require_access
from omnigent.server.routes._auth_helpers import (
    require_access_and_level_sync as _require_access_and_level_sync,
)
from omnigent.server.routes._auth_helpers import require_user as _require_user
from omnigent.server.routes._errors import session_not_found as _session_not_found
from omnigent.server.schemas import (
    SessionSubscriptionList,
    SessionSubscriptionObject,
    SessionSubscriptionRequest,
)
from omnigent.stores import ConversationStore
from omnigent.stores.conversation_store import (
    MAX_SUBSCRIPTIONS_PER_SESSION,
    SessionSubscription,
    SubscriptionCycleError,
    SubscriptionLimitError,
)
from omnigent.stores.permission_store import PermissionStore

_LIST_SCAN = 100


def register_subscriptions_routes(
    router: APIRouter,
    *,
    conversation_store: ConversationStore,
    auth_provider: AuthProvider | None = None,
    permission_store: PermissionStore | None = None,
) -> None:
    """Register the session subscription routes on router."""

    async def _live_session(session_id: str) -> str | None:
        conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        if conv is None:
            raise _session_not_found()
        if conv.archived:
            raise OmnigentError(f"Session {session_id!r} is archived.", code=ErrorCode.CONFLICT)
        return conv.live_status

    @router.post("/sessions/{session_id}/subscriptions")
    async def subscribe_session(
        request: Request,
        session_id: str,
        body: SessionSubscriptionRequest,
    ) -> SessionSubscriptionObject:
        """
        Subscribe this session to another session's turn ends and prompts.

        From now on this session gets a ``[System: …]`` message whenever the
        watched session ends a turn (completed, cancelled or failed) or blocks
        on a prompt; a prompt it is already blocked on is delivered at once.
        With ``quiet_seconds``, a completed turn end is held that long and a
        newer one replaces it, so a busy session wakes this one once it settles;
        failures, cancels, prompts and an end whose last reply has a line
        starting ``DONE``, ``USER NEEDED`` or ``PARKED`` still post at once. Subscribing again only sets
        ``quiet_seconds``. The watched session is unchanged: no parent link,
        runner or lifecycle coupling.

        Requires edit access to this session and read access to the watched one.

        :raises OmnigentError: 400 for a self-subscription, 404 for an unknown
            or unreadable session, 409 when either session is archived or the
            watched session already hears this one through subscriptions (they
            would wake each other in a loop), when there are too many
            subscriptions to follow to rule that out, or when this session
            already watches the most sessions one session can.
        """
        user_id = _require_user(request, auth_provider)
        target_id = body.session_id
        from omnigent.server.auth import RESERVED_USER_LOCAL
        from omnigent.server.feature_flags import Feature
        from omnigent.tools.builtins.session_aliases import is_role_alias, validate_role_alias

        if is_role_alias(target_id):
            flags = getattr(request.app.state, "feature_flags", None)
            if flags is not None and not flags.enabled(Feature.SESSION_ROLE_ALIASES):
                raise OmnigentError("Session role aliases are disabled", code=ErrorCode.FORBIDDEN)
            try:
                canonical_alias = validate_role_alias(target_id)
            except ValueError as exc:
                raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from None
            record = await asyncio.to_thread(
                conversation_store.get_session_role_alias,
                user_id or RESERVED_USER_LOCAL,
                canonical_alias,
            )
            if record is None:
                raise OmnigentError(
                    f"Session role alias {canonical_alias!r} is not bound.",
                    code=ErrorCode.NOT_FOUND,
                )
            target_id = record.session_id
        await _require_access(
            user_id, session_id, LEVEL_EDIT, permission_store, conversation_store
        )
        await _require_access(user_id, target_id, LEVEL_READ, permission_store, conversation_store)
        if target_id == session_id:
            raise OmnigentError(
                "A session cannot subscribe to itself.", code=ErrorCode.INVALID_INPUT
            )
        subscriber_live_status = await _live_session(session_id)
        await _live_session(target_id)
        quiet_seconds = body.quiet_seconds or None
        try:
            created = await asyncio.to_thread(
                conversation_store.add_session_subscription,
                session_id,
                target_id,
                quiet_seconds=quiet_seconds,
            )
        except SubscriptionLimitError:
            raise session_subscriptions.subscription_limit_error(session_id) from None
        except SubscriptionCycleError as cycle:
            raise OmnigentError(
                f"Session {target_id!r} could not be checked for a subscription loop back to "
                f"{session_id!r}: too many subscriptions to follow."
                if cycle.bounded
                else f"Session {target_id!r} already hears {session_id!r} through "
                "subscriptions; subscribing back would wake them in a loop forever.",
                code=ErrorCode.CONFLICT,
            ) from None
        if created:
            # Only a new subscription replays prompts; a repeat already heard them.
            try:
                await session_subscriptions.record_pending_prompts(session_id, target_id)
            except Exception:
                # Undo, so a retried request is new again and replays them.
                await asyncio.to_thread(
                    conversation_store.delete_session_subscription, session_id, target_id
                )
                raise
        effective_status = (
            session_live_state.last_live_status(session_id) or subscriber_live_status
        )
        session_wait_telemetry.on_subscription_added(
            conversation_store,
            session_id,
            target_id,
            live_status=effective_status,
        )
        return SessionSubscriptionObject(
            subscriber_id=session_id, session_id=target_id, quiet_seconds=quiet_seconds
        )

    @router.delete("/sessions/{session_id}/subscriptions/{target_id}", status_code=204)
    async def unsubscribe_session(request: Request, session_id: str, target_id: str) -> Response:
        """
        Stop this session hearing about another session. Idempotent.

        Requires edit access to this session.
        """
        user_id = _require_user(request, auth_provider)
        await _require_access(
            user_id, session_id, LEVEL_EDIT, permission_store, conversation_store
        )
        await asyncio.to_thread(
            conversation_store.delete_session_subscription, session_id, target_id
        )
        await idle_queue.drop_subscription_notices(conversation_store, session_id, target_id)
        return Response(status_code=204)

    @router.get("/sessions/{session_id}/subscriptions")
    async def list_session_subscriptions(
        request: Request,
        session_id: str,
        after: str | None = Query(
            default=None, description="Continuation key: the previous page's ``last_id``."
        ),
        limit: int = Query(default=100, ge=1, le=100),
    ) -> SessionSubscriptionList:
        """
        List one page of the sessions this session is subscribed to, by session id.

        Requires read access to this session. Watched sessions the caller
        cannot read are left out, and never show up as a continuation key.
        """
        user_id = _require_user(request, auth_provider)

        def _read_subscriptions() -> tuple[list[SessionSubscription], bool]:
            # Authorization, existence, page scan, and target access share one checkout.
            with shared_read_scope():
                access = _require_access_and_level_sync(
                    user_id,
                    session_id,
                    LEVEL_READ,
                    permission_store,
                    conversation_store,
                    load_conversation=False,
                )
                if (
                    not access.conversation_verified
                    and not conversation_parent_id(conversation_store, session_id)[0]
                ):
                    raise _session_not_found()
                return _readable_page(user_id, session_id, after, limit)

        page, has_more = await asyncio.to_thread(_read_subscriptions)
        return SessionSubscriptionList(
            data=[
                SessionSubscriptionObject(
                    subscriber_id=session_id,
                    session_id=sub.target_id,
                    quiet_seconds=sub.quiet_seconds,
                )
                for sub in page
            ],
            last_id=page[-1].target_id if page else None,
            has_more=has_more,
        )

    def _readable_page(
        user_id: str | None, session_id: str, after: str | None, limit: int
    ) -> tuple[list[SessionSubscription], bool]:
        """Up to *limit* watched sessions the caller can read, and whether more follow."""
        page: list[SessionSubscription] = []
        list_settings = getattr(conversation_store, "list_session_subscription_settings", None)
        while True:
            # Skipping unreadable targets may scan all of them: at most
            # MAX_SUBSCRIPTIONS_PER_SESSION rows, the cap on creating them.
            batch: list[SessionSubscription]
            if list_settings is not None:
                batch = list_settings(session_id, after=after, limit=_LIST_SCAN)
            else:
                target_ids = conversation_store.list_session_subscriptions(
                    session_id, after=after, limit=_LIST_SCAN
                )
                settings = (
                    conversation_store.get_session_subscriptions(session_id, target_ids)
                    if target_ids
                    else {}
                )
                batch = [
                    settings.get(target_id, SessionSubscription(session_id, target_id, None))
                    for target_id in target_ids
                ]
            if user_id is not None and permission_store is not None and batch:
                readable = filter_accessible_sessions(
                    user_id,
                    [sub.target_id for sub in batch],
                    LEVEL_READ,
                    permission_store,
                    conversation_store,
                )
            else:
                readable = None
            for sub in batch:
                if readable is not None and sub.target_id not in readable:
                    continue
                if len(page) == limit:
                    return page, True
                page.append(sub)
            if len(batch) < _LIST_SCAN:
                return page, False
            after = batch[-1].target_id
