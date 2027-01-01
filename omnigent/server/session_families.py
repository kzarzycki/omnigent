"""Owner-private sibling creation and sidebar family projections."""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import Mapping, MutableMapping, Sequence
from itertools import batched
from typing import Any

from fastapi import Request

from omnigent.entities import Conversation, SessionPermission
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.auth import LEVEL_OWNER
from omnigent.server.feature_flags import Feature
from omnigent.server.schemas import SessionFamily
from omnigent.server.session_orchestration import require_owned_session
from omnigent.server.sharing_settings import SiblingSessionDestinations
from omnigent.stores.conversation_store import (
    CREATED_BY_SESSION_LABEL_KEY,
    PROJECT_IDENTITY_LABEL_KEY,
    SIDE_CHAT_LABEL_KEY,
    SIDE_CHAT_SOURCE_LABEL_KEY,
    ConversationStore,
    ProjectFence,
    family_pinned_label_key,
    family_representative,
    is_agent_created,
)
from omnigent.stores.permission_store import PermissionStore

# Holds a full list page and its families, so they take one query, and stays below
# SQLite's limit of 32766 bound values.
_FAMILY_GRANT_BATCH_SIZE = 10_000
_logger = logging.getLogger(__name__)


def authorize_sibling_source(
    request: Request,
    source_id: str,
    user_id: str | None,
    conversations: ConversationStore,
    permissions: PermissionStore | None,
    *,
    parent_id: str | None,
    host_id: str | None,
    host_type: str,
) -> Conversation:
    if not request.app.state.feature_flags.enabled(Feature.SIBLING_SESSIONS):
        raise OmnigentError("Nested agents are disabled", code=ErrorCode.FORBIDDEN)
    if parent_id is not None or permissions is None or user_id is None:
        raise OmnigentError(
            "Siblings require an owned source and no execution parent",
            code=ErrorCode.INVALID_INPUT,
        )
    source = require_owned_session(source_id, user_id, conversations, permissions, private=True)
    while (
        source.parent_conversation_id is not None or source.labels.get(SIDE_CHAT_LABEL_KEY) == "1"
    ):
        source = require_owned_session(
            source.parent_conversation_id or source.labels[SIDE_CHAT_SOURCE_LABEL_KEY],
            user_id,
            conversations,
            permissions,
            private=True,
        )
    require_sibling_destination(request, source.host_id, host_id=host_id, host_type=host_type)
    if host_id is not None:
        host_store = getattr(request.app.state, "host_store", None)
        host = host_store.get_host(host_id) if host_store else None
        if host is not None and host.sandbox_provider and source.host_id != host.host_id:
            raise OmnigentError(
                "Only the source session's sandbox can be reused", code=ErrorCode.FORBIDDEN
            )
    return source


def require_sibling_destination(
    request: Request,
    source_host_id: str | None,
    *,
    host_id: str | None,
    host_type: str,
) -> None:
    """Apply the same destination policy to creation and subsequent host launches."""
    destinations = SiblingSessionDestinations.coerce(
        getattr(
            request.app.state,
            "sibling_session_destinations",
            lambda: SiblingSessionDestinations.ANY_HOST,
        )()
    )
    if host_type == "managed":
        if destinations is SiblingSessionDestinations.CURRENT_HOST:
            raise OmnigentError(
                "Add nested agent is limited to the current host by server policy",
                code=ErrorCode.FORBIDDEN,
            )
    elif destinations is not SiblingSessionDestinations.ANY_HOST and (
        host_id is None or host_id != source_host_id
    ):
        allowed = (
            "the current host"
            if destinations is SiblingSessionDestinations.CURRENT_HOST
            else "the current host or a new managed sandbox"
        )
        raise OmnigentError(
            f"Add nested agent is limited to {allowed} by server policy",
            code=ErrorCode.FORBIDDEN,
        )


async def complete_sibling_creation(
    conversations: ConversationStore,
    source_id: str,
    session_id: str,
    *,
    user_id: str | None,
    fence_project: ProjectFence = False,
) -> None:
    from omnigent.stores.conversation_store import ProjectFenceOptions

    fence_options: ProjectFenceOptions = {"fence_project": fence_project} if fence_project else {}
    try:
        await asyncio.to_thread(
            conversations.add_new_sibling, source_id, session_id, user_id=user_id, **fence_options
        )
    except Exception:
        # No runner or fresh sandbox has been launched yet.
        try:
            await conversations.delete_conversation(session_id)
        except Exception:
            _logger.exception("Failed to discard rejected sibling %s", session_id)
        raise


def try_project_families_cached(
    conversations: ConversationStore,
    permissions: PermissionStore | None,
    sessions: list[Conversation],
    user_id: str | None,
    *,
    known_ownership: Mapping[str, bool] | None = None,
) -> dict[str, SessionFamily] | None:
    """Non-blocking cache-only variant of :func:`project_families` for ``expand=False``."""
    candidates = [item for item in sessions if item.family_id is not None]
    if not candidates or (permissions is not None and user_id is None):
        return {}

    def try_owned_ids(session_ids: list[str]) -> set[str] | None:
        if permissions is None:
            return set(session_ids)
        if not session_ids:
            return set()
        owned: set[str] = set()
        unknown: list[str] = []
        if known_ownership is not None:
            for sid in session_ids:
                known = known_ownership.get(sid)
                if known is True:
                    owned.add(sid)
                elif known is None:
                    unknown.append(sid)
        else:
            unknown = session_ids
        if unknown:
            try_list = getattr(type(permissions), "try_list_for_sessions_cached", None)
            if try_list is None:
                return None
            cached_grants = permissions.try_list_for_sessions_cached(  # type: ignore[attr-defined]
                unknown, user_id=user_id
            )
            if cached_grants is None:
                return None
            for grants in cached_grants.values():
                for grant in grants:
                    if grant.level == LEVEL_OWNER and grant.user_id == user_id:
                        owned.add(grant.conversation_id)
        return owned

    candidate_owners = try_owned_ids([item.id for item in candidates])
    if candidate_owners is None:
        return None
    family_ids = list(
        dict.fromkeys(
            item.family_id
            for item in candidates
            if item.family_id is not None and item.id in candidate_owners
        )
    )
    if not family_ids:
        return {}
    try_summaries = getattr(type(conversations), "try_get_session_family_summaries_cached", None)
    if try_summaries is None:
        return None
    summaries_by_family = conversations.try_get_session_family_summaries_cached(family_ids)  # type: ignore[attr-defined]
    if summaries_by_family is None:
        return None
    member_owners = try_owned_ids(
        [member.id for members in summaries_by_family.values() for member in members]
    )
    if member_owners is None:
        return None

    families: dict[str, SessionFamily] = {}
    seen: set[str] = set()
    pin_key = family_pinned_label_key(user_id)
    for item in candidates:
        family_id = item.family_id
        assert family_id is not None
        if family_id in seen or item.id not in candidate_owners:
            continue
        seen.add(family_id)
        members = summaries_by_family.get(family_id, [])
        owned = [member for member in members if member.id in member_owners]
        representative = family_representative(owned, family_id)
        info = SessionFamily(
            id=family_id,
            representative_id=representative.id if representative else None,
            representative_title=representative.title if representative else None,
            role_created=representative is not None and _role_created(representative, owned),
            pinned=pin_key in item.labels,
            pinned_at=item.labels.get(pin_key),
        )
        for member in owned:
            families[member.id] = info
    return families


def _role_created(representative: Any, members: Sequence[Any]) -> bool:
    """Whether a role session in *members* started *representative* in its own project."""
    labels = representative.labels or {}
    creator = labels.get(CREATED_BY_SESSION_LABEL_KEY)
    return is_agent_created(labels) and any(
        member.id == creator
        and PROJECT_IDENTITY_LABEL_KEY in (member.labels or {})
        and member.project_id == representative.project_id
        for member in members
    )


def project_families(
    conversations: ConversationStore,
    permissions: PermissionStore | None,
    sessions: list[Conversation],
    user_id: str | None,
    *,
    expand: bool = False,
    include_archived: bool = False,
    archived_only: bool = False,
    known_ownership: Mapping[str, bool] | None = None,
    grants_by_session: MutableMapping[str, list[SessionPermission]] | None = None,
) -> tuple[list[Conversation], dict[str, SessionFamily]]:
    """
    Annotate rows; only explicitly opted-in sidebar lists expand their families.

    :param grants_by_session: When given, filled with every grant on the
        returned rows. Family members are read first, so the rows' and the
        members' grants come from one query and the caller needs no second read.
    """
    candidates = [item for item in sessions if item.family_id is not None]

    def read_all_grants(session_ids: list[str]) -> None:
        if permissions is None or grants_by_session is None:
            return
        missing = [sid for sid in dict.fromkeys(session_ids) if sid not in grants_by_session]
        for batch in batched(missing, _FAMILY_GRANT_BATCH_SIZE):
            grants_by_session.update(permissions.list_for_sessions(list(batch)))

    session_ids = [item.id for item in sessions]
    if permissions is not None and user_id is None:
        read_all_grants(session_ids)
        return sessions, {}

    def owned_ids(session_ids: list[str]) -> set[str]:
        if permissions is None:
            return set(session_ids)
        if not session_ids:
            return set()
        if grants_by_session is not None:
            return {
                sid
                for sid in session_ids
                for grant in grants_by_session.get(sid, ())
                if grant.level == LEVEL_OWNER and grant.user_id == user_id
            }
        owned: set[str] = set()
        unknown: list[str] = []
        if known_ownership is not None:
            for sid in session_ids:
                known = known_ownership.get(sid)
                if known is True:
                    owned.add(sid)
                elif known is None:
                    unknown.append(sid)
        else:
            unknown = session_ids
        if unknown:
            owned.update(
                grant.conversation_id
                for batch in batched(unknown, _FAMILY_GRANT_BATCH_SIZE)
                for grants in permissions.list_for_sessions(list(batch), user_id=user_id).values()
                for grant in grants
                if grant.level == LEVEL_OWNER and grant.user_id == user_id
            )
        return owned

    read_together = grants_by_session is not None and permissions is not None
    # Reading grants together needs the members first, so a family is read before
    # its row's ownership is known; the loops below still drop rows not owned.
    candidate_owners = set() if read_together else owned_ids([item.id for item in candidates])
    family_ids = list(
        dict.fromkeys(
            item.family_id
            for item in candidates
            if item.family_id is not None and (read_together or item.id in candidate_owners)
        )
    )
    use_summaries = bool(family_ids) and hasattr(
        type(conversations), "get_session_family_summaries"
    )
    if use_summaries:
        summaries_by_family = conversations.get_session_family_summaries(family_ids)  # type: ignore[attr-defined]
        if read_together:
            read_all_grants(
                session_ids
                + [member.id for members in summaries_by_family.values() for member in members]
            )
            candidate_owners = owned_ids([item.id for item in candidates])
        member_owners = owned_ids(
            [member.id for members in summaries_by_family.values() for member in members]
        )
        result = {item.id: item for item in sessions}
        families: dict[str, SessionFamily] = {}
        seen: set[str] = set()
        pin_key = family_pinned_label_key(user_id)
        missing_expand_ids: list[str] = []
        for item in candidates:
            family_id = item.family_id
            assert family_id is not None
            if family_id in seen or item.id not in candidate_owners:
                continue
            seen.add(family_id)
            members = summaries_by_family.get(family_id, [])
            owned = [member for member in members if member.id in member_owners]
            representative = family_representative(owned, family_id)
            info = SessionFamily(
                id=family_id,
                representative_id=representative.id if representative else None,
                representative_title=representative.title if representative else None,
                role_created=representative is not None and _role_created(representative, owned),
                pinned=pin_key in item.labels,
                pinned_at=item.labels.get(pin_key),
            )
            for member in owned:
                families[member.id] = info
                if (
                    expand
                    and member.id not in result
                    and (
                        member.archived
                        if archived_only
                        else (include_archived or not member.archived)
                    )
                ):
                    missing_expand_ids.append(member.id)
        if missing_expand_ids:
            get_convs = conversations.get_conversations
            params = inspect.signature(get_convs).parameters
            if "include_detail_blobs" in params or any(
                param.kind is inspect.Parameter.VAR_KEYWORD for param in params.values()
            ):
                expanded = get_convs(missing_expand_ids, include_detail_blobs=False)
            else:
                expanded = get_convs(missing_expand_ids)
            for mid in missing_expand_ids:
                conv = expanded.get(mid)
                if conv is not None:
                    result[mid] = conv
        return list(result.values()), families

    if family_ids:
        get_families = conversations.get_session_families
        params = inspect.signature(get_families).parameters
        if "include_detail_blobs" in params or any(
            param.kind is inspect.Parameter.VAR_KEYWORD for param in params.values()
        ):
            members_by_family = get_families(family_ids, include_detail_blobs=False)
        else:
            members_by_family = get_families(family_ids)
    else:
        members_by_family = {}
    if read_together:
        read_all_grants(
            session_ids
            + [member.id for members in members_by_family.values() for member in members]
        )
        candidate_owners = owned_ids([item.id for item in candidates])
    member_owners = owned_ids(
        [member.id for members in members_by_family.values() for member in members]
    )
    result = {item.id: item for item in sessions}
    families = {}
    seen = set()
    pin_key = family_pinned_label_key(user_id)
    for item in candidates:
        family_id = item.family_id
        assert family_id is not None
        if family_id in seen or item.id not in candidate_owners:
            continue
        seen.add(family_id)
        members = members_by_family.get(family_id, [])
        owned = [member for member in members if member.id in member_owners]
        representative = family_representative(owned, family_id)
        info = SessionFamily(
            id=family_id,
            representative_id=representative.id if representative else None,
            representative_title=representative.title if representative else None,
            role_created=representative is not None and _role_created(representative, owned),
            pinned=pin_key in item.labels,
            pinned_at=item.labels.get(pin_key),
        )
        for member in owned:
            families[member.id] = info
            if expand and (
                member.archived if archived_only else (include_archived or not member.archived)
            ):
                result[member.id] = member
    return list(result.values()), families
