"""Routes for per-session policy CRUD.

Session policies are managed via
``POST/GET/PATCH/DELETE /v1/sessions/{session_id}/policies[/{policy_id}]``.

The List endpoint merges store-persisted (``source="session"``) and
spec-declared (``source="spec"``) policies so the UI shows a unified
view. Spec policies have ``id=None`` and cannot be patched or deleted.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from typing import Any

from fastapi import APIRouter, Request
from sqlalchemy.exc import IntegrityError

from omnigent.entities import Conversation, Policy
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.inner._subprocess_lifecycle import to_thread_joined
from omnigent.native import policy_allow_cache
from omnigent.policies.registry import (
    get_entry,
    is_registered_handler,
    validate_factory_params,
)
from omnigent.runtime import get_caps
from omnigent.runtime.policies.builder import invalidate_session_policy_specs_cache
from omnigent.server.auth import LEVEL_EDIT, LEVEL_READ, AuthProvider
from omnigent.server.routes._auth_helpers import get_user_id, require_access
from omnigent.server.routes._errors import session_not_found
from omnigent.server.schemas import (
    _DOTTED_PATH_RE,
    CreateSessionPolicyRequest,
    UpdateSessionPolicyRequest,
)
from omnigent.spec.types import FunctionPolicySpec, PolicySpec
from omnigent.stores import ConversationStore
from omnigent.stores.conversation_store import RUNNER_LIVENESS_TTL_S
from omnigent.stores.permission_store import PermissionStore
from omnigent.stores.policy_store import PolicyStore
from omnigent.telemetry import emit as _tel_emit
from omnigent.telemetry.anon import anon_user_id as _tel_anon_user_id
from omnigent.telemetry.events import PolicyDeletedEvent as _TelPolicyDeletedEvent
from omnigent.telemetry.events import PolicyRegisteredEvent as _TelPolicyRegisteredEvent
from omnigent.telemetry.installation_id import get_installation_id as _get_installation_id

_logger = logging.getLogger(__name__)


async def require_registered_policy_handler(
    handler: str, factory_params: dict[str, Any] | None
) -> None:
    """Refuse a Python policy handler outside the registry, or arguments it rejects.

    The policy engine imports and calls the handler's dotted path, so an
    unregistered one would run arbitrary code. A server admin adds custom
    handlers to the registry with the ``policy_modules`` config.

    :raises OmnigentError: ``INVALID_INPUT`` for either problem.
    """
    if not is_registered_handler(handler):
        raise OmnigentError(
            f"Policy handler '{handler}' is not registered. Only "
            f"handlers from the policy registry (browse "
            f"GET /v1/policy-registry) may be attached; a server admin "
            f"must add custom handlers via the 'policy_modules' config.",
            code=ErrorCode.INVALID_INPUT,
        )
    # Off the event loop: a handler's validator can evaluate user code (CEL dry runs).
    validation_error = await asyncio.to_thread(validate_factory_params, handler, factory_params)
    if validation_error:
        raise OmnigentError(validation_error, code=ErrorCode.INVALID_INPUT)


def _generate_policy_id() -> str:
    """Generate a unique policy identifier.

    :returns: A bare 32-char hex uuid,
        e.g. ``"a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6"``.
    """
    return uuid.uuid4().hex


def _entity_to_response(policy: Policy) -> dict[str, Any]:
    """Convert a :class:`Policy` entity to a session policy response dict.

    :param policy: The entity to convert.
    :returns: Dict matching :class:`SessionPolicyObject` shape.
    """
    result: dict[str, Any] = {
        "id": policy.id,
        "object": "session.policy",
        "name": policy.name,
        "type": policy.type,
        "handler": policy.handler,
        "enabled": policy.enabled,
        "source": "session",
        "created_at": policy.created_at,
        "updated_at": policy.updated_at,
    }
    if policy.factory_params is not None:
        result["factory_params"] = policy.factory_params
    return result


def _spec_to_response(spec: PolicySpec, source: str) -> dict[str, Any]:
    """Convert a :class:`PolicySpec` to a policy list response dict.

    Used to surface admin (server-wide) policies in the list
    endpoint alongside session policies.

    :param spec: The policy spec from ``RuntimeCaps.default_policies``.
    :param source: Origin label, e.g. ``"admin"``.
    :returns: Dict matching the session policy response shape.
    """
    handler: str | None = None
    policy_type = "unknown"
    if isinstance(spec, FunctionPolicySpec) and spec.function:
        handler = spec.function.path
        policy_type = "function"

    # Look up registry for a description.
    description = None
    if handler:
        entry = get_entry(handler)
        description = entry.description if entry else handler

    return {
        "id": None,
        "object": "session.policy",
        "name": spec.name,
        "type": policy_type,
        "handler": handler,
        "enabled": True,
        "source": source,
        "description": description,
        "created_at": 0,
        "updated_at": None,
    }


#: Runner event that tells a session's native hooks a policy list changed.
POLICY_CHANGE_EVENT = "policy_change"

# How long one runner gets to confirm it closed its window.
_POLICY_CHANGE_TIMEOUT_S = 5.0

# Sessions this process granted an allow window to, by monotonic expiry, so a
# server-wide policy change can tell their runners.
# custom-lint: disable-next=workspace-scoped-cache -- ids and expiries only
_allow_windows: dict[str, float] = {}

# A window granted before a restart is in no list above.
_STARTED_AT = time.monotonic()


def note_allow_window(session_id: str, seconds: float) -> None:
    """
    Remember that *session_id*'s hooks may reuse an ALLOW for *seconds*.

    :param session_id: The evaluated session, e.g. ``"conv_abc123"``.
    :param seconds: The granted window.
    :returns: None.
    """
    now = time.monotonic()
    for stale in [key for key, expiry in _allow_windows.items() if expiry <= now]:
        del _allow_windows[stale]
    _allow_windows[session_id] = now + seconds


async def _close_runner_window(session_id: str) -> bool:
    """
    Ask the session's runner to close its allow window.

    :param session_id: The session, e.g. ``"conv_abc123"``.
    :returns: ``True`` only when the runner confirmed it.
    """
    from omnigent.server.routes._sessions.common import get_server_runner_router
    from omnigent.server.routes._sessions.helpers import _forward_session_change_to_runner

    try:
        result = await _forward_session_change_to_runner(
            session_id,
            get_server_runner_router(),
            {"type": POLICY_CHANGE_EVENT},
            timeout_s=_POLICY_CHANGE_TIMEOUT_S,
        )
    except Exception:  # Unconfirmed: the caller waits the window out.
        _logger.warning("policy change: runner not told for %s", session_id, exc_info=True)
        return False
    return result is not None and 200 <= result.status_code < 300


async def _wait_out_allow_windows(changed_at: float) -> None:
    """
    Sleep until every window granted before *changed_at* has expired.

    A window runs from a policy read made no later than the change, so one
    window after it none is open, on any replica or after a server restart.

    :param changed_at: ``time.monotonic()`` just after the change was stored.
    :returns: None.
    """
    window = policy_allow_cache.window_seconds(get_caps().native_hook_allow_cache_seconds)
    if window > 0:
        # One extra second covers the hook's whole-second expiry.
        await asyncio.sleep(max(0.0, changed_at + window + 1.0 - time.monotonic()))


async def notify_runners_of_policy_change(
    conversation_store: ConversationStore, session_id: str, *, may_restrict: bool = True
) -> None:
    """
    Close the allow windows of a session and its sub-agents before returning.

    Native hooks may be reusing a no-policy ALLOW
    (``omnigent.native.policy_allow_cache``). Sub-agents inherit the session's
    policies, so their runners are told too. When the change can restrict and
    any runner bound to the tree does not confirm, this waits the window out.

    :param conversation_store: Store used to read the session and its sub-agents.
    :param session_id: The session whose policies changed, e.g. ``"conv_abc123"``.
    :param may_restrict: ``False`` for a removal, which no open window can violate.
    :returns: None.
    """
    from omnigent.server.routes._sessions.helpers import _descendant_sessions

    changed_at = time.monotonic()

    def read_tree() -> list[Conversation]:
        root = conversation_store.get_conversation(session_id)
        children = _descendant_sessions(conversation_store, session_id)
        return ([root] if root is not None else []) + children

    try:
        tree = await asyncio.to_thread(read_tree)
    except Exception:  # Unknown tree: tell the session, then wait.
        _logger.warning("policy change: could not list %s's tree", session_id, exc_info=True)
        await _close_runner_window(session_id)
        confirmed = False
    else:
        closed = await asyncio.gather(*(_close_runner_window(conv.id) for conv in tree))
        # A session with no runner has no hooks holding a window.
        confirmed = all(ok or not conv.runner_id for ok, conv in zip(closed, tree, strict=True))
    if may_restrict and not confirmed:
        await _wait_out_allow_windows(changed_at)


async def notify_runners_of_default_policy_change(
    conversation_store: ConversationStore, *, may_restrict: bool = True
) -> None:
    """
    Close allow windows after a server-wide policy change, before returning.

    Every session that may hold a window is told: those this process granted
    one, and those bound to a runner seen live on any replica. When the change
    can restrict, this waits the window out if any of them does not confirm,
    if the deployment is host-sharded (another replica's grants cannot be
    confirmed from here), or if this server started less than a window ago and
    sessions are bound to runners that may not have reported back yet.

    :param conversation_store: Store used to list the runner-bound sessions.
    :param may_restrict: ``False`` for a removal, which no open window can violate.
    :returns: None.
    """
    from omnigent.server.routes._host_launch import _deployment_is_sharded

    changed_at = time.monotonic()
    window = policy_allow_cache.window_seconds(get_caps().native_hook_allow_cache_seconds)
    just_started = changed_at < _STARTED_AT + window + 1.0

    def read_bound() -> tuple[list[str], bool]:
        live = conversation_store.list_runner_bound_session_ids(
            live_since=int(time.time()) - RUNNER_LIVENESS_TTL_S
        )
        unseen = just_started and bool(
            conversation_store.list_runner_bound_session_ids(live_since=None)
        )
        return live, unseen

    try:
        bound, unseen = await asyncio.to_thread(read_bound)
    except Exception:  # Unknown sessions: tell the granted ones, then wait.
        _logger.warning("policy change: could not list runner-bound sessions", exc_info=True)
        bound, unseen = [], True
    # Read after the store, so a grant made while it was listing is included.
    granted = [key for key, expiry in _allow_windows.items() if expiry > changed_at]
    closed = await asyncio.gather(
        *(_close_runner_window(session_id) for session_id in dict.fromkeys(granted + bound))
    )
    confirmed = all(closed) and not unseen and not _deployment_is_sharded()
    if may_restrict and not confirmed:
        await _wait_out_allow_windows(changed_at)


def create_session_policies_router(
    store: PolicyStore,
    conversation_store: ConversationStore,
    auth_provider: AuthProvider | None = None,
    permission_store: PermissionStore | None = None,
) -> APIRouter:
    """Build the session policies router.

    All routes are scoped to
    ``/sessions/{session_id}/policies[/{policy_id}]``.

    When both ``permission_store`` and ``conversation_store``
    are provided (multi-user mode), every handler enforces
    session-level access: read endpoints require ``LEVEL_READ``,
    mutating endpoints require ``LEVEL_EDIT``.

    :param store: The shared :class:`PolicyStore` instance.
    :param conversation_store: Conversation store used to verify
        the session exists and by the permission checker for
        sub-agent session delegation.
    :param auth_provider: Auth provider used to identify the
        requesting user. ``None`` in single-user mode.
    :param permission_store: Permission store used to check
        session-level access grants. ``None`` disables
        permission enforcement.
    :returns: A configured :class:`APIRouter`.
    """
    router = APIRouter()

    # Store calls run in a worker so a slow database doesn't stall the event loop.
    # Writes also run one at a time: the store checks that a policy name is free
    # before it inserts or renames, and on a non-SQLite database two overlapping
    # writes could both pass that check. On the event loop they never overlapped;
    # this lock keeps that within the process.
    write_lock = asyncio.Lock()

    async def _require_session_exists(session_id: str) -> None:
        """Raise 404 if the session does not exist.

        :param session_id: The session to check, e.g.
            ``"conv_abc123"``.
        :raises OmnigentError: 404 if the session is not found.
        """
        conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        if conv is None:
            raise session_not_found()

    @router.post("/sessions/{session_id}/policies")
    async def create_policy(
        request: Request,
        session_id: str,
        body: CreateSessionPolicyRequest,
    ) -> dict[str, Any]:
        """Create a new session policy.

        Requires ``LEVEL_EDIT`` on the session in multi-user mode.

        :param request: The incoming request, used to extract the
            user identity.
        :param session_id: The owning session, e.g.
            ``"conv_abc123"``.
        :param body: Policy payload including name, type, and
            handler.
        :returns: The created policy as a serialized dict.
        :raises OmnigentError: 401/403 if the user lacks edit
            permission, 404 if the session is not found, or 409
            if a policy with the same name already exists.
        """
        user_id = get_user_id(request, auth_provider)
        if permission_store is not None:
            await require_access(
                user_id, session_id, LEVEL_EDIT, permission_store, conversation_store
            )
        await _require_session_exists(session_id)
        if body.type == "python":
            await require_registered_policy_handler(body.handler, body.factory_params)
        policy_id = _generate_policy_id()

        def _create() -> Policy:
            # The cache eviction rides in the same worker call, so a request
            # cancelled after the write still evicts.
            created = store.create(
                policy_id=policy_id,
                session_id=session_id,
                name=body.name,
                type=body.type,
                handler=body.handler,
                factory_params=body.factory_params,
            )
            invalidate_session_policy_specs_cache(session_id)
            return created

        try:
            async with write_lock:
                policy = await to_thread_joined(_create)
        except IntegrityError as exc:
            raise OmnigentError(
                f"Policy with name '{body.name}' already exists in this session",
                code=ErrorCode.CONFLICT,
            ) from exc
        await notify_runners_of_policy_change(conversation_store, session_id)
        _logger.info(
            "session_policies/create: user=%s created policy_id=%s session_id=%s handler=%s",
            user_id or "(single-user)",
            policy.id,
            session_id,
            policy.handler,
        )
        try:
            _srv_id = _get_installation_id()
            _anon = _tel_anon_user_id(user_id, _srv_id)
            _tel_emit(
                _TelPolicyRegisteredEvent(
                    installation_id=_srv_id,
                    handler=policy.handler,
                    policy_type=policy.type,
                    scope="session",
                    session_id=session_id,
                    anon_user_id=_anon,
                )
            )
        except Exception:  # noqa: BLE001
            pass
        return _entity_to_response(policy)

    @router.get("/sessions/{session_id}/policies")
    async def list_policies(
        request: Request,
        session_id: str,
    ) -> dict[str, Any]:
        """List all policies for a session.

        Returns both store-persisted (``source="session"``) and
        spec-declared (``source="spec"``) policies. Spec policies
        have ``id=None`` and cannot be patched or deleted.

        Requires ``LEVEL_READ`` on the session in multi-user mode.

        :param request: The incoming request, used to extract the
            user identity.
        :param session_id: The session to query, e.g.
            ``"conv_abc123"``.
        :returns: ``{"object": "list", "data": [...]}``.
        :raises OmnigentError: 401/403 if the user lacks read
            permission, 404 if the session is not found.
        """
        user_id = get_user_id(request, auth_provider)
        if permission_store is not None:
            await require_access(
                user_id, session_id, LEVEL_READ, permission_store, conversation_store
            )
        await _require_session_exists(session_id)
        # Admin (server-wide) policies from the --config YAML.
        admin_specs = get_caps().default_policies
        admin_data = [_spec_to_response(s, "admin") for s in admin_specs]
        # Session policies from the store.
        session_policies = await asyncio.to_thread(store.list_for_session, session_id)
        session_data = [_entity_to_response(p) for p in session_policies]
        return {"object": "list", "data": admin_data + session_data}

    @router.get("/sessions/{session_id}/policies/{policy_id}")
    async def get_policy(
        request: Request,
        session_id: str,
        policy_id: str,
    ) -> dict[str, Any]:
        """Get a single session policy.

        Requires ``LEVEL_READ`` on the session in multi-user mode.

        :param request: The incoming request, used to extract the
            user identity.
        :param session_id: The owning session, e.g.
            ``"conv_abc123"``.
        :param policy_id: The policy to retrieve, e.g.
            ``"pol_abc123"``.
        :returns: The policy as a serialized dict.
        :raises OmnigentError: 401/403 if the user lacks read
            permission, or 404 if the policy is not found.
        """
        user_id = get_user_id(request, auth_provider)
        if permission_store is not None:
            await require_access(
                user_id, session_id, LEVEL_READ, permission_store, conversation_store
            )
        policy = await asyncio.to_thread(store.get, policy_id, session_id)
        if policy is None:
            raise OmnigentError("Policy not found", code=ErrorCode.NOT_FOUND)
        return _entity_to_response(policy)

    @router.patch("/sessions/{session_id}/policies/{policy_id}")
    async def update_policy(
        request: Request,
        session_id: str,
        policy_id: str,
        body: UpdateSessionPolicyRequest,
    ) -> dict[str, Any]:
        """Update a session policy's mutable fields.

        ``type`` is immutable — the caller must delete and
        re-create to change it. Requires ``LEVEL_EDIT``.

        :param request: The incoming request, used to extract the
            user identity.
        :param session_id: The owning session, e.g.
            ``"conv_abc123"``.
        :param policy_id: The policy to update, e.g.
            ``"pol_abc123"``.
        :param body: Fields to update; ``None`` fields are left
            unchanged.
        :returns: The updated policy as a serialized dict.
        :raises OmnigentError: 401/403 if the user lacks edit
            permission, 404 if the policy is not found, or 409 if
            renaming would collide with another policy in this
            session.
        """
        user_id = get_user_id(request, auth_provider)
        if permission_store is not None:
            await require_access(
                user_id, session_id, LEVEL_EDIT, permission_store, conversation_store
            )
        # Validate handler against the existing policy's type.
        if body.handler is not None:
            existing = await asyncio.to_thread(store.get, policy_id, session_id)
            if existing is None:
                raise OmnigentError("Policy not found", code=ErrorCode.NOT_FOUND)
            if existing.type == "url" and not body.handler.startswith("https://"):
                raise OmnigentError(
                    "handler must be an https:// URL for type 'url'",
                    code=ErrorCode.INVALID_INPUT,
                )
            if existing.type == "python":
                if not re.match(_DOTTED_PATH_RE, body.handler):
                    raise OmnigentError(
                        "handler must be a valid dotted import path for type 'python'",
                        code=ErrorCode.INVALID_INPUT,
                    )
                # Same registry allowlist as create: a PATCH
                # must not be a back door to point a policy at an
                # arbitrary, unregistered callable.
                if not is_registered_handler(body.handler):
                    raise OmnigentError(
                        f"Policy handler '{body.handler}' is not registered. Only "
                        f"handlers from the policy registry (browse "
                        f"GET /v1/policy-registry) may be attached; a server admin "
                        f"must add custom handlers via the 'policy_modules' config.",
                        code=ErrorCode.INVALID_INPUT,
                    )

        def _update() -> Policy | None:
            updated = store.update(
                policy_id,
                session_id,
                name=body.name,
                handler=body.handler,
                enabled=body.enabled,
            )
            if updated is not None:
                invalidate_session_policy_specs_cache(session_id)
            return updated

        try:
            async with write_lock:
                policy = await to_thread_joined(_update)
        except IntegrityError as exc:
            raise OmnigentError(
                f"Policy with name '{body.name}' already exists in this session",
                code=ErrorCode.CONFLICT,
            ) from exc
        if policy is None:
            raise OmnigentError("Policy not found", code=ErrorCode.NOT_FOUND)
        await notify_runners_of_policy_change(conversation_store, session_id)
        _logger.info(
            "session_policies/update: user=%s updated policy_id=%s session_id=%s",
            user_id or "(single-user)",
            policy_id,
            session_id,
        )
        return _entity_to_response(policy)

    @router.delete("/sessions/{session_id}/policies/{policy_id}")
    async def delete_policy(
        request: Request,
        session_id: str,
        policy_id: str,
    ) -> dict[str, Any]:
        """Delete a session policy.

        Idempotent — deleting a missing policy returns 204.
        Requires ``LEVEL_EDIT``.

        :param request: The incoming request, used to extract the
            user identity.
        :param session_id: The owning session, e.g.
            ``"conv_abc123"``.
        :param policy_id: The policy to delete, e.g.
            ``"pol_abc123"``.
        :returns: ``{"deleted": true}``.
        :raises OmnigentError: 401/403 if the user lacks edit
            permission.
        """
        user_id = get_user_id(request, auth_provider)
        if permission_store is not None:
            await require_access(
                user_id, session_id, LEVEL_EDIT, permission_store, conversation_store
            )

        def _delete() -> None:
            store.delete(policy_id, session_id)
            invalidate_session_policy_specs_cache(session_id)

        async with write_lock:
            await to_thread_joined(_delete)
        await notify_runners_of_policy_change(conversation_store, session_id, may_restrict=False)
        _logger.info(
            "session_policies/delete: user=%s deleted policy_id=%s session_id=%s",
            user_id or "(single-user)",
            policy_id,
            session_id,
        )
        try:
            _srv_id = _get_installation_id()
            _anon = _tel_anon_user_id(user_id, _srv_id)
            _tel_emit(
                _TelPolicyDeletedEvent(
                    installation_id=_srv_id,
                    scope="session",
                    session_id=session_id,
                    anon_user_id=_anon,
                )
            )
        except Exception:  # noqa: BLE001
            pass
        return {"deleted": True}

    return router
