"""Items and child-session routes."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import replace

from fastapi import (
    APIRouter,
    HTTPException,
    Query,
    Request,
    Response,
)
from pydantic import TypeAdapter

from omnigent.db.utils import shared_read_scope
from omnigent.entities import Conversation, ConversationItem
from omnigent.entities.conversation import ITEM_TYPE_TO_DATA_CLS
from omnigent.entities.pagination import PagedList
from omnigent.errors import StaleCursorError
from omnigent.harness_aliases import canonicalize_harness, is_native_harness
from omnigent.runtime.agent_cache import AgentCache
from omnigent.runtime.policies.approval import _ELICITATION_MODE
from omnigent.server._elicitation_registry import (
    _harness_elicitation_owners,
    _harness_elicitation_registry,
    _harness_parked_elicitations,
    _harness_pre_resolved_elicitations,
    _ParkedHarnessElicitation,
    _PreResolvedHarnessElicitation,
)
from omnigent.server.agent_session_scope import (
    SESSION_SCOPE_LABEL_KEYS,
    agent_scope_enabled,
    visible_sessions,
)
from omnigent.server.auth import (
    LEVEL_OWNER,
    LEVEL_READ,
    AuthProvider,
    level_satisfies,
)
from omnigent.server.message_sender import runner_message_content, session_sender_context
from omnigent.server.permissions import (
    check_session_access,
    filter_accessible_sessions,
    session_admin,
)
from omnigent.server.routes._auth_helpers import SessionAccess, require_access_and_level_sync
from omnigent.server.routes._auth_helpers import (
    get_user_id as _get_user_id,
)
from omnigent.server.routes._auth_helpers import (
    is_session_owner as _is_session_owner,
)
from omnigent.server.routes._auth_helpers import (
    require_access_and_level as _require_access_and_level,
)
from omnigent.server.routes._auth_helpers import (
    require_user as _require_user,
)
from omnigent.server.routes._errors import (
    STALE_CURSOR_RESPONSE,
)
from omnigent.server.routes._errors import session_not_found as _session_not_found
from omnigent.server.routes._json_response import json_model_response
from omnigent.server.routes._sessions.common import (
    _session_status_cache,
    get_server_runner_router,
    set_server_runner_router,
)
from omnigent.server.routes._sessions.helpers import (
    SessionLiveness,
    _fast_json_response,
    _resolve_harness,
)
from omnigent.server.routes._sessions.orchestration import (
    _agent_costs,
    _child_session_summaries_from_conversations,
    _settle_orphaned_running_rows,
)
from omnigent.server.schemas import (
    AgentCostList,
    ChildSessionList,
    PaginatedList,
    SessionItemList,
    SideChatList,
    SideChatSummary,
)
from omnigent.stores import AgentStore, ConversationStore
from omnigent.stores.conversation_store import (
    HISTORY_ORIGINS,
    SIDE_CHAT_SOURCE_RESPONSE_LABEL_KEY,
    SPAWN_TREE_READ_CAP,
    runner_seen_is_fresh,
)
from omnigent.stores.permission_store import PermissionStore

# ``?descendants=true`` depth: the default matches the CLI tree and the web
# Agents rail; the cap bounds the in-memory walk.
_DEFAULT_DESCENDANT_DEPTH = 3
_MAX_DESCENDANT_DEPTH = 10
_SEARCH_HISTORY_CANDIDATE_CAP = 500
_SEARCH_HISTORY_MAX_CANDIDATES = 5_000


def _parse_origin_filter(raw: str | None, *, param_name: str) -> tuple[str, ...] | None:
    """Parse and validate a comma-separated message origin filter."""
    if raw is None or not raw.strip():
        return None
    parts = tuple(part.strip() for part in raw.split(",") if part.strip())
    invalid = [part for part in parts if part not in HISTORY_ORIGINS]
    if invalid:
        allowed = ", ".join(sorted(HISTORY_ORIGINS))
        raise HTTPException(
            status_code=422,
            detail=f"Invalid {param_name} value(s): {', '.join(invalid)}. Expected one of: {allowed}",
        )
    return parts or None


# ``?descendants=true`` reads at most this many sub-agents of one spawn tree;
# a bigger tree gets the one-level listing instead, which clients walk.
_SPAWN_TREE_READ_CAP = SPAWN_TREE_READ_CAP
# The item types ``GET /sessions/{id}/items`` can filter by.
_ITEM_TYPE_PATTERN = f"^({'|'.join(ITEM_TYPE_TO_DATA_CLS)})$"
_ITEM_PAGE_ADAPTER = TypeAdapter(PaginatedList)


def _is_settle_candidate(conv: Conversation) -> bool:
    """Whether a read would consider *conv* for settling, before any owner check.

    Mirrors the cheap filters in ``_settle_orphaned_running_rows``, so a read
    with no candidate never needs the parent-chain OWNER check.
    """
    return (
        conv.agent_id is not None
        and conv.runner_id is not None
        and conv.live_status in ("running", "waiting")
        and _session_status_cache.get(conv.id) is None
        and not runner_seen_is_fresh(conv.runner_last_seen)
    )


def register_items_routes(
    router: APIRouter,
    *,
    conversation_store: ConversationStore,
    agent_store: AgentStore,
    auth_provider: AuthProvider | None = None,
    permission_store: PermissionStore | None = None,
    liveness_lookup: Callable[[list[str]], dict[str, SessionLiveness]] | None = None,
    agent_cache: AgentCache | None = None,
) -> None:
    """Register the items routes on router."""

    async def _may_settle_children(
        user_id: str | None, parent: Conversation, displayed_level: int | None
    ) -> bool:
        """Whether the caller may settle the orphaned children of *parent*.

        Only a top-level session's displayed level is authoritative. A
        sub-agent's direct grant can be narrower than what its parent chain
        gives, so it always resolves OWNER through the chain. Permissions off
        settles for everyone.

        :param user_id: The authenticated caller.
        :param parent: The session whose children are listed.
        :param displayed_level: The caller's level from the access check.
        :returns: ``True`` when the caller owns the parent (or is admin).
        """
        if permission_store is None:
            return True
        if parent.parent_conversation_id is None and level_satisfies(displayed_level, LEVEL_OWNER):
            return True
        return await asyncio.to_thread(
            check_session_access,
            user_id,
            parent.id,
            LEVEL_OWNER,
            permission_store,
            conversation_store,
        )

    def _owner_check(
        user_id: str | None, parent: Conversation, displayed_level: int | None
    ) -> Callable[[], Awaitable[bool]]:
        """Return a memoised, lazy OWNER check for *parent*'s children.

        The parent-chain query runs at most once, and only when a read finds a
        settle candidate.
        """
        resolved: list[bool] = []

        async def may_settle() -> bool:
            if not resolved:
                resolved.append(await _may_settle_children(user_id, parent, displayed_level))
            return resolved[0]

        return may_settle

    async def _settle_children(
        request: Request, rows: list[Conversation], may_settle: Callable[[], Awaitable[bool]]
    ) -> None:
        """Settle orphaned ``running`` children as the session list does, so
        the tree and runners polling this list never see a dead turn as live.
        Only the parent's owner may settle; the owner check runs only when a
        row is a candidate. See :func:`_may_settle_children`."""
        if not any(_is_settle_candidate(conv) for conv in rows):
            return
        if not await may_settle():
            return
        await _settle_orphaned_running_rows(
            rows,
            conversation_store=conversation_store,
            request=request,
            liveness_lookup=liveness_lookup,
            host_store=getattr(request.app.state, "host_store", None),
            host_session_recoverer=getattr(request.app.state, "host_session_recoverer", None),
            may_settle=lambda _conv: True,
        )

    @router.get(
        "/sessions/{session_id}/items",
        response_model=None,
        responses={200: {"model": SessionItemList}, **STALE_CURSOR_RESPONSE},
    )
    async def list_session_items(
        request: Request,
        session_id: str,
        limit: int = Query(default=100, ge=1, le=1000),
        after: str | None = Query(default=None),
        before: str | None = Query(default=None),
        order: str = Query(default="asc", pattern="^(asc|desc)$"),
        type: str | None = Query(default=None, pattern=_ITEM_TYPE_PATTERN),
        origin: str | None = Query(default=None),
        exclude_origins: str | None = Query(default=None),
        role: str | None = Query(default=None, pattern="^(user|assistant)$"),
        query: str | None = Query(default=None),
        since: int | None = Query(default=None, ge=0),
        until: int | None = Query(default=None, ge=0),
    ) -> Response:
        """
        List items in a session with cursor-based pagination and optional filters.

        Delegates to the conversation items store — session_id is
        the conversation_id. Same pagination contract as
        ``GET /v1/conversations/{id}/items``.

        :param session_id: Session/conversation identifier,
            e.g. ``"conv_abc123"``.
        :param limit: Maximum number of items to return
            (1-1000, default 100).
        :param after: Cursor — return items after this item ID,
            e.g. ``"msg_abc123"``.
        :param before: Cursor — return items before this item ID.
        :param order: Sort order, ``"asc"`` (chronological,
            default) or ``"desc"``.
        :param type: Only items of this type, e.g. ``"message"``; ``None``
            lists every type. An unknown type is a 422.
        :param origin: Optional message origin filter (single or comma-separated
            values from ``human``, ``assistant``, ``session``, ``system``).
        :param exclude_origins: Optional comma-separated message origins to exclude.
        :param role: Optional message role filter (``"user"`` or ``"assistant"``).
        :param query: Optional case-insensitive substring filter across item content.
        :param since: Optional inclusive lower Unix timestamp bound on ``created_at``.
        :param until: Optional inclusive upper Unix timestamp bound on ``created_at``.
        :returns: A page of flattened conversation items, documented as
            :class:`SessionItemList`.
        :raises OmnigentError: 404 if no session exists.
        """
        # An empty cursor (``?after=``) means the same as omitting it.
        after = after or None
        before = before or None
        parsed_origin = _parse_origin_filter(origin, param_name="origin")
        parsed_exclude = _parse_origin_filter(exclude_origins, param_name="exclude_origins")
        normalized_query = query if query else None
        user_id = _get_user_id(request, auth_provider)

        def _read_page() -> tuple[Conversation, PagedList[ConversationItem]]:
            # Keep the access check and page on one checkout. Sender context
            # uses project and harness metadata, not the session's labels.
            with shared_read_scope():
                access = require_access_and_level_sync(
                    user_id,
                    session_id,
                    LEVEL_READ,
                    permission_store,
                    conversation_store,
                    label_keys=(),
                )
                conv = access.conversation or conversation_store.get_conversation(
                    session_id, label_keys=()
                )
                if conv is None:
                    raise _session_not_found()
                return conv, conversation_store.list_items(
                    session_id,
                    limit=limit,
                    after=after,
                    before=before,
                    order=order,
                    type=type,
                    origin=",".join(parsed_origin) if parsed_origin else None,
                    exclude_origins=parsed_exclude,
                    role=role,
                    query=normalized_query,
                    since=since,
                    until=until,
                )

        conv, page = await asyncio.to_thread(_read_page)
        data = [m.to_api_dict() for m in page.data]
        if await session_sender_context(request.app, conv):
            harness = canonicalize_harness(
                await asyncio.to_thread(
                    _resolve_harness, conv, agent_store=agent_store, agent_cache=agent_cache
                )
            )
            # Only SDK replay reads this; native transcripts replay what was typed.
            if harness not in {None, "auto"} and not is_native_harness(harness):
                for item in data:
                    content = item.get("content", [])
                    if item.get("type") != "message" or item.get("role") != "user":
                        continue
                    # The same rendering as live delivery: the sender beside the text.
                    rendered = runner_message_content(content, item.get("created_by"), harness)
                    if rendered != content:
                        item["agent_content"] = rendered
        payload = PaginatedList(
            data=data,
            first_id=page.first_id,
            last_id=page.last_id,
            has_more=page.has_more,
        )
        # Keep Pydantic's UTF-8 bytes: model_dump_json would decode the entire page
        # to a string only for Starlette to encode it again on the event loop.
        return Response(
            content=_ITEM_PAGE_ADAPTER.dump_json(payload, by_alias=True),
            media_type="application/json",
        )

    @router.get("/sessions/{session_id}/search", response_model=None)
    async def search_session_items(
        request: Request,
        session_id: str,
        q: str = Query(min_length=1),
        before: int | None = Query(default=None, ge=0),
    ) -> dict[str, object]:
        """
        Locate the items in one window of a session whose text contains ``q``.

        Backs the chat's find bar: ids only, so the client loads history up to
        a match and scrolls to it. Same match rule as session search. Each
        request scans a fixed window of items, newest first; the client walks
        older windows with ``next_before`` until ``has_more`` is false.

        :param session_id: Session/conversation identifier, e.g. ``"conv_abc123"``.
        :param q: The text to find (case-insensitive substring), e.g. ``"deploy"``.
        :param before: Position cursor from a previous page's ``next_before``;
            omit to start at the newest item.
        :returns: ``{"data": [{"id", "response_id"}, ...], "has_more": bool,
            "next_before": int | None}``, matches in chat order.
        :raises OmnigentError: 404 if no session exists or the caller can't read it.
        """
        user_id = _get_user_id(request, auth_provider)
        access = await _require_access_and_level(
            user_id, session_id, LEVEL_READ, permission_store, conversation_store
        )
        conv = access.conversation
        if conv is None:
            conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
            if conv is None:
                raise _session_not_found()
        matches, next_before = await asyncio.to_thread(
            conversation_store.find_item_matches, session_id, q, before=before
        )
        return {
            "data": [
                {"id": item_id, "response_id": response_id} for item_id, response_id in matches
            ],
            "has_more": next_before is not None,
            "next_before": next_before,
        }

    # ── GET /sessions/{session_id}/agent_costs ───────────────────

    @router.get(
        "/sessions/{session_id}/agent_costs",
        response_model=AgentCostList,
        responses={**STALE_CURSOR_RESPONSE},
    )
    async def list_agent_costs(
        request: Request,
        session_id: str,
        limit: int = Query(default=100, ge=1, le=1000),
        after: str | None = Query(default=None),
    ) -> AgentCostList:
        """
        List display costs for a session and the sub-agents beneath it.

        Subtree totals come from one spawn-tree read (ids, parents and usage
        only) bounded like ``child_sessions?descendants=true``; a tree past
        that cap reports no costs. READ on the session covers its
        descendants, as for ``child_sessions``.

        :param request: Inbound HTTP request carrying the caller identity.
        :param session_id: Session whose subtree to report, e.g. ``"conv_abc123"``.
        :param limit: Maximum agents in the page (1-1000, default 100).
        :param after: Id of the last agent of the previous page, or ``None``.
        :returns: A page of :class:`AgentCostList` in spawn-tree order.
        :raises OmnigentError: 403 without READ; 404 when no session exists.
        :raises StaleCursorError: If *after* is not an agent of the subtree, or
            the tree outgrew the read cap since the page it came from.
        """
        user_id = _get_user_id(request, auth_provider)
        access = await _require_access_and_level(
            user_id, session_id, LEVEL_READ, permission_store, conversation_store
        )
        conv = access.conversation
        if conv is None:
            conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        if conv is None:
            raise _session_not_found()
        tree = await asyncio.to_thread(
            conversation_store.list_spawn_tree_usage,
            conv.root_conversation_id or conv.id,
            # The tree's root row plus up to the cap of sub-agents.
            limit=_SPAWN_TREE_READ_CAP + 1,
        )
        if tree.has_more:
            if after is not None:
                # The tree outgrew one read since the first page: the client restarts.
                raise StaleCursorError(after)
            # Subtree totals need the whole tree, so an oversized one reports none.
            return AgentCostList()
        rows = tree.data
        visible_ids: set[str] | None = None
        if agent_scope_enabled(request):
            conversations = await asyncio.to_thread(
                conversation_store.get_conversations,
                [row.id for row in rows],
                label_keys=SESSION_SCOPE_LABEL_KEYS,
            )
            visible_ids = {
                row.id for row in await visible_sessions(request, list(conversations.values()))
            }
            # Keep ancestry for visible grandchildren, but exclude hidden usage from totals.
            rows = [
                row if row.id in visible_ids else replace(row, session_usage={}) for row in rows
            ]
        costs = [
            cost
            for cost in _agent_costs(rows, conv.id)
            if visible_ids is None or cost.id in visible_ids
        ]
        start = 0
        if after is not None:
            position = next((i for i, cost in enumerate(costs) if cost.id == after), None)
            if position is None:
                raise StaleCursorError(after)
            start = position + 1
        window = costs[start : start + limit]
        return AgentCostList(
            data=window,
            first_id=window[0].id if window else None,
            last_id=window[-1].id if window else None,
            has_more=start + limit < len(costs),
        )

    # ── GET /sessions/{session_id}/child_sessions ────────────────

    @router.get(
        "/sessions/{session_id}/child_sessions",
        response_model=None,
        responses={200: {"model": ChildSessionList}, **STALE_CURSOR_RESPONSE},
    )
    async def list_child_sessions(
        request: Request,
        session_id: str,
        limit: int = Query(default=20, ge=1, le=1000),
        after: str | None = Query(default=None),
        before: str | None = Query(default=None),
        order: str = Query(default="desc", pattern="^(asc|desc)$"),
        tool: str | None = Query(default=None),
        session_name: str | None = Query(default=None),
        descendants: bool = Query(default=False),
        max_depth: int = Query(default=_DEFAULT_DESCENDANT_DEPTH, ge=1, le=_MAX_DESCENDANT_DEPTH),
    ) -> Response:
        """
        List sub-agent (child) sessions under a parent session.

        Returns a page of :class:`ChildSessionSummary` objects
        derived from child conversations (``kind="sub_agent"``,
        ``parent_conversation_id=session_id``) plus each child's
        latest task. Powers the web / REPL debug surfaces' "child
        sessions" panel without parsing parent
        ``function_call_output`` JSON handles. Pagination contract
        matches :func:`list_session_items` so existing client code
        can reuse the same cursor logic.

        :param request: Inbound HTTP request; carries the caller
            identity used to authorize READ on the parent session.
        :param session_id: Parent session/conversation identifier,
            e.g. ``"conv_abc123"``.
        :param limit: Maximum number of children to return
            (1-1000, default 20 — sub-agent fan-out is typically
            sparse compared to conversation items).
        :param after: Cursor — return children whose id appears
            after this one in sort order,
            e.g. ``"conv_child123"``.
        :param before: Cursor — return children before this one.
        :param order: Sort direction, ``"desc"`` (newest-first,
            default) or ``"asc"``. Sort column is ``created_at``.
        :param tool: When set, only return children whose title
            starts with this agent type (the segment before the
            ``":"``). Combined with ``session_name`` to form the
            exact title ``"{tool}:{session_name}"`` for server-side
            filtering.
        :param session_name: When set alongside ``tool``, only
            return children whose title matches
            ``"{tool}:{session_name}"`` exactly.
        :param descendants: Return the whole subtree down to *max_depth*
            in one response instead of one level, so a client drawing the
            sub-agent tree makes one request rather than one per node.
            Rows come breadth-first, each parent's children newest-first
            (the order a per-level walk sees), with ``parent_session_id``
            set to the row's own parent and ``depth`` set. *limit* and
            *after* page through that order. A spawn tree of more than
            2000 sub-agents gets the one-level listing instead (rows without
            ``depth``), as from a server without this flag. *before*,
            *order* and the title filters do not apply.
        :param max_depth: Levels to return with *descendants*, ``1`` for
            direct children only.
        :returns: A :class:`PaginatedList` of
            :class:`ChildSessionSummary` objects.
        :raises OmnigentError: 403 if the caller lacks READ on
            ``session_id``; 404 if no session exists there.
        """
        # An empty cursor (``?after=``) means the same as omitting it.
        after = after or None
        before = before or None
        user_id = _get_user_id(request, auth_provider)
        title_filter = f"{tool}:{session_name}" if tool and session_name else None

        def _read_children() -> PagedList[Conversation]:
            return conversation_store.list_conversations(
                limit=limit,
                after=after,
                before=before,
                kind="sub_agent",
                parent_conversation_id=session_id,
                order=order,
                sort_by="created_at",
                title=title_filter,
            )

        def _read_listing() -> tuple[SessionAccess, Conversation, PagedList[Conversation]]:
            # One worker hop and one pool checkout: READ on the parent (no
            # cross-user enumeration), the parent row and the listing.
            with shared_read_scope():
                access = require_access_and_level_sync(
                    user_id, session_id, LEVEL_READ, permission_store, conversation_store
                )
                parent = access.conversation or conversation_store.get_conversation(session_id)
                if parent is None:
                    raise _session_not_found()
                if not descendants:
                    return access, parent, _read_children()
                tree = conversation_store.list_spawn_tree(
                    parent.root_conversation_id or parent.id,
                    # The tree's root row plus up to the cap of sub-agents.
                    limit=_SPAWN_TREE_READ_CAP + 1,
                )
                return access, parent, tree

        access, parent, page = await asyncio.to_thread(_read_listing)
        may_settle = _owner_check(user_id, parent, access.level)
        if descendants:
            subtree = await _list_descendant_sessions(
                request, parent, may_settle, page, limit=limit, after=after, max_depth=max_depth
            )
            if subtree is not None:
                return json_model_response(subtree)
            page = await asyncio.to_thread(_read_children)
        visible = await visible_sessions(request, page.data)
        await _settle_children(request, visible, may_settle)
        data = await _child_session_summaries_from_conversations(
            visible,
            session_id,
            conversation_store,
        )
        return json_model_response(
            PaginatedList(
                data=data,
                first_id=page.first_id,
                last_id=page.last_id,
                has_more=page.has_more,
            )
        )

    async def _list_descendant_sessions(
        request: Request,
        parent: Conversation,
        may_settle: Callable[[], Awaitable[bool]],
        page: PagedList[Conversation],
        *,
        limit: int,
        after: str | None,
        max_depth: int,
    ) -> PaginatedList | None:
        """Return a page of *parent*'s sub-agent subtree, breadth-first.

        Every sub-agent records the root of its spawn tree, so one bounded
        read (:meth:`ConversationStore.list_spawn_tree`) returns the whole
        tree and the subtree is cut out in memory. READ on *parent* covers
        its descendants: a sub-agent's access is its parent chain's.

        :param parent: The session the caller was authorized on.
        :param page: That bounded read of *parent*'s spawn tree.
        :param limit: Maximum rows in the page.
        :param after: Id of the last row of the previous page, or ``None``.
        :param max_depth: Levels below *parent* to include.
        :returns: The page with ``depth`` set, or ``None`` when the spawn tree
            is too big for one read, in which case the caller answers with
            the one-level listing a server without ``descendants`` gives.
        :raises StaleCursorError: If *after* is not a row of the subtree, or
            the tree outgrew one read since the page it came from.
        """
        if page.has_more:
            if after is not None:
                # The tree outgrew one read since the first page: this cursor
                # cannot continue, so the client restarts.
                raise StaleCursorError(after)
            return None
        # Rows come in the store's one-level listing order, so grouping keeps
        # each parent's children in the order a per-level walk reads them.
        children_of: dict[str, list[Conversation]] = {}
        for row in page.data:
            # An archived sub-agent hides its subtree, as in a per-level walk.
            if row.parent_conversation_id and not row.archived:
                children_of.setdefault(row.parent_conversation_id, []).append(row)
        ordered: list[Conversation] = []
        depths: dict[str, int] = {}
        parent_ids: dict[str, str] = {}
        frontier = [parent.id]
        seen = {parent.id}
        depth = 0
        while frontier and depth < max_depth:
            depth += 1
            next_frontier: list[str] = []
            for node_id in frontier:
                for child in children_of.get(node_id, ()):
                    if child.id in seen:
                        continue
                    seen.add(child.id)
                    ordered.append(child)
                    depths[child.id] = depth
                    parent_ids[child.id] = node_id
                    next_frontier.append(child.id)
            frontier = next_frontier
        start = 0
        if after is not None:
            position = next((i for i, c in enumerate(ordered) if c.id == after), None)
            if position is None:
                raise StaleCursorError(after)
            start = position + 1
        window = ordered[start : start + limit]
        visible = await visible_sessions(request, window)
        await _settle_children(request, visible, may_settle)
        summaries = await _child_session_summaries_from_conversations(
            visible, parent.id, conversation_store, parent_ids=parent_ids
        )
        data = [s.model_copy(update={"depth": depths[s.id]}) for s in summaries]
        return PaginatedList(
            data=data,
            first_id=window[0].id if window else None,
            last_id=window[-1].id if window else None,
            has_more=start + limit < len(ordered),
        )

    # ── GET /sessions/{session_id}/side_chats ────────────────────

    @router.get(
        "/sessions/{session_id}/side_chats",
        response_model=None,
        responses={200: {"model": SideChatList}},
    )
    async def list_side_chats(
        request: Request,
        session_id: str,
        limit: int = Query(default=20, ge=1, le=20),
        after: str | None = Query(default=None),
    ) -> PaginatedList:
        """
        List the side chats available in a session's Workspace rail.

        Only the owner of the session's root starts side chats there, so only
        that owner gets any, in id order; anyone else, admins included, gets an
        empty page. Opening and closing tabs is local to each device.

        :param request: Inbound HTTP request; carries the caller identity.
        :param session_id: Parent session id, e.g. ``"conv_abc123"``.
        :param limit: Maximum side chats to return (1-20, default 20).
        :param after: Cursor: the previous page's ``last_id``.
        :returns: A :class:`PaginatedList` of :class:`SideChatSummary`.
        :raises OmnigentError: 403 if the caller lacks READ on
            ``session_id``; 404 if no session exists there.
        """
        # An empty cursor (``?after=``) means the same as omitting it.
        after = after or None
        user_id = _get_user_id(request, auth_provider)
        access = await _require_access_and_level(
            user_id, session_id, LEVEL_READ, permission_store, conversation_store
        )
        parent = access.conversation or await asyncio.to_thread(
            conversation_store.get_conversation, session_id
        )
        if parent is None:
            raise _session_not_found()
        # Only the owner of the parent's root starts its side chats, so they are all theirs.
        if not await asyncio.to_thread(
            _is_session_owner,
            user_id,
            parent,
            auth_provider=auth_provider,
            permission_store=permission_store,
        ):
            return PaginatedList(data=[], has_more=False)
        ids = await asyncio.to_thread(
            conversation_store.list_side_chat_ids, parent.id, after=after, limit=limit + 1
        )
        has_more = len(ids) > limit
        ids = ids[:limit]
        rows = await asyncio.to_thread(conversation_store.get_conversations, ids)
        return PaginatedList(
            data=[
                SideChatSummary(
                    id=side_id,
                    created_at=rows[side_id].created_at,
                    title=rows[side_id].title,
                    source_response_id=(rows[side_id].labels or {}).get(
                        SIDE_CHAT_SOURCE_RESPONSE_LABEL_KEY
                    ),
                )
                for side_id in ids
                if side_id in rows
            ],
            first_id=ids[0] if ids else None,
            last_id=ids[-1] if ids else None,
            has_more=has_more,
        )


def register_history_search_routes(
    router: APIRouter,
    *,
    conversation_store: ConversationStore,
    auth_provider: AuthProvider | None = None,
    permission_store: PermissionStore | None = None,
) -> None:
    """Register static ``/sessions/search-history`` before ``/sessions/{session_id}``."""

    @router.get("/sessions/search-history", response_model=None)
    async def search_session_history(
        request: Request,
        conversation_id: str | None = Query(default=None),
        project_id: str | None = Query(default=None),
        query: str | None = Query(default=None),
        origin: str | None = Query(default=None),
        exclude_origins: str | None = Query(default=None),
        role: str | None = Query(default=None, pattern="^(user|assistant)$"),
        since: int | None = Query(default=None, ge=0),
        until: int | None = Query(default=None, ge=0),
        include_archived: bool = Query(default=False),
        limit: int = Query(default=20, ge=1, le=200),
        order: str = Query(default="desc", pattern="^(asc|desc)$"),
        timeout_s: float = Query(default=5.0, gt=0.0, le=15.0),
    ) -> dict[str, object]:
        """Search conversation history across one or many readable sessions.

        Strictly enforces ``LEVEL_READ`` and active agent session scopes before
        querying items so callers can never read or discover inaccessible sessions.
        """
        parsed_origin = _parse_origin_filter(origin, param_name="origin")
        parsed_exclude = _parse_origin_filter(exclude_origins, param_name="exclude_origins")
        normalized_query = query if query else None
        normalized_conversation_id = (
            conversation_id.strip() if conversation_id and conversation_id.strip() else None
        )
        normalized_project_id = project_id.strip() if project_id and project_id.strip() else None
        scoped = agent_scope_enabled(request)
        deadline = time.monotonic() + timeout_s
        candidates_truncated = False

        if normalized_conversation_id is not None:
            user_id = _get_user_id(request, auth_provider)

            def _resolve_single() -> Conversation:
                with shared_read_scope():
                    access = require_access_and_level_sync(
                        user_id,
                        normalized_conversation_id,
                        LEVEL_READ,
                        permission_store,
                        conversation_store,
                        label_keys=SESSION_SCOPE_LABEL_KEYS if scoped else (),
                    )
                    conv = access.conversation or conversation_store.get_conversation(
                        normalized_conversation_id,
                        label_keys=SESSION_SCOPE_LABEL_KEYS if scoped else (),
                    )
                    if conv is None:
                        raise _session_not_found()
                    return conv

            async def _resolve_and_authorize_single() -> Conversation:
                resolved = await asyncio.to_thread(_resolve_single)
                if scoped and not await visible_sessions(request, [resolved]):
                    raise _session_not_found()
                return resolved

            remaining_for_candidates = deadline - time.monotonic()
            if remaining_for_candidates <= 0:
                return {"data": [], "has_more": False, "truncated": True}
            try:
                conv = await asyncio.wait_for(
                    _resolve_and_authorize_single(),
                    timeout=remaining_for_candidates,
                )
            except TimeoutError:
                return {"data": [], "has_more": False, "truncated": True}
            if normalized_project_id is not None and conv.project_id != normalized_project_id:
                return {"data": [], "has_more": False, "truncated": False}
            authorized_convs = [conv]
        else:
            # Fail closed with 401 when auth is enabled and caller is unauthenticated.
            user_id = _require_user(request, auth_provider)

            scope_guard = request.app.state.agent_session_scope if scoped else None

            def _filter_scope(rows: list[Conversation]) -> list[Conversation]:
                if scope_guard is None or not rows:
                    return rows
                loaded = conversation_store.get_conversations(
                    [c.id for c in rows],
                    label_keys=SESSION_SCOPE_LABEL_KEYS,
                )
                with_labels = [loaded[c.id] for c in rows if c.id in loaded]
                if not with_labels:
                    return []
                hidden = scope_guard.hidden_ids(request, with_labels)
                return [c for c in with_labels if c.id not in hidden]

            def _resolve_multi() -> tuple[list[Conversation], bool]:
                with shared_read_scope():
                    truncated = False
                    scope_project_ids: list[str] | None = None
                    if scope_guard is not None:
                        source = scope_guard.source(request)
                        if source is not None:
                            if source.unresolved or not source.sessions:
                                scope_project_ids = []
                            else:
                                filed_projects = {
                                    pid for _, pid in source.sessions if pid is not None
                                }
                                ordinary_origins = scope_guard._ordinary_projects(
                                    request, filed_projects
                                )
                                if not (filed_projects <= ordinary_origins):
                                    # Factory-scoped caller: push the exact allowed project into
                                    # SQL so out-of-scope rows are never fetched or paginated.
                                    scope_project_ids = (
                                        list(filed_projects) if len(filed_projects) == 1 else []
                                    )

                    if scope_project_ids is not None and not scope_project_ids:
                        return [], False

                    if normalized_project_id is not None:
                        if (
                            scope_project_ids is not None
                            and normalized_project_id not in scope_project_ids
                        ):
                            return [], False
                        candidates = conversation_store.list_conversations_by_project_id(
                            normalized_project_id,
                            include_archived=include_archived,
                            limit=None,
                            deadline=deadline,
                        )
                        if time.monotonic() >= deadline:
                            truncated = True
                        if permission_store is not None and candidates:
                            allowed_ids = filter_accessible_sessions(
                                user_id,
                                [c.id for c in candidates],
                                LEVEL_READ,
                                permission_store,
                                conversation_store,
                            )
                            candidates = [c for c in candidates if c.id in allowed_ids]
                        candidates = _filter_scope(candidates)
                        if len(candidates) > _SEARCH_HISTORY_MAX_CANDIDATES:
                            candidates = candidates[:_SEARCH_HISTORY_MAX_CANDIDATES]
                            truncated = True
                        return candidates, truncated

                    is_admin = bool(
                        permission_store is not None
                        and user_id is not None
                        and session_admin(permission_store.is_admin(user_id))
                    )
                    accessible_by = None if (permission_store is None or is_admin) else user_id
                    page_size = max(1, _SEARCH_HISTORY_CANDIDATE_CAP)
                    cursor: str | None = None
                    candidates = []
                    while True:
                        if time.monotonic() >= deadline:
                            truncated = True
                            break
                        page = conversation_store.list_conversations(
                            limit=page_size,
                            after=cursor,
                            kind="any",
                            accessible_by=accessible_by,
                            include_archived=include_archived,
                            project_ids=scope_project_ids,
                            sort_by="updated_at",
                            order="desc",
                        )
                        page_convs = list(page.data)
                        if permission_store is not None and page_convs:
                            allowed_ids = filter_accessible_sessions(
                                user_id,
                                [c.id for c in page_convs],
                                LEVEL_READ,
                                permission_store,
                                conversation_store,
                            )
                            page_convs = [c for c in page_convs if c.id in allowed_ids]
                        page_convs = _filter_scope(page_convs)
                        candidates.extend(page_convs)
                        if len(candidates) > _SEARCH_HISTORY_MAX_CANDIDATES:
                            candidates = candidates[:_SEARCH_HISTORY_MAX_CANDIDATES]
                            truncated = True
                            break
                        if not page.has_more or not page.last_id or page.last_id == cursor:
                            break
                        cursor = page.last_id
                    return candidates, truncated

            remaining_for_candidates = deadline - time.monotonic()
            if remaining_for_candidates <= 0:
                return {"data": [], "has_more": False, "truncated": True}
            try:
                authorized_convs, candidates_truncated = await asyncio.wait_for(
                    asyncio.to_thread(_resolve_multi),
                    timeout=remaining_for_candidates,
                )
            except TimeoutError:
                return {"data": [], "has_more": False, "truncated": True}

        remaining_s = deadline - time.monotonic()
        if not authorized_convs:
            return {
                "data": [],
                "has_more": False,
                "truncated": candidates_truncated or remaining_s <= 0,
            }
        if remaining_s <= 0:
            return {"data": [], "has_more": False, "truncated": True}

        title_by_id = {c.id: c.title for c in authorized_convs}
        authorized_ids = [c.id for c in authorized_convs]
        hits, has_more, timed_out = await asyncio.to_thread(
            conversation_store.search_history_items,
            authorized_ids,
            query=normalized_query,
            origin=",".join(parsed_origin) if parsed_origin else None,
            exclude_origins=parsed_exclude,
            role=role,
            since=since,
            until=until,
            limit=limit,
            order=order,
            timeout_s=remaining_s,
        )
        data: list[dict[str, object]] = []
        for hit in hits:
            entry: dict[str, object] = {
                "conversation_id": hit.conversation_id,
                "conversation_title": title_by_id.get(hit.conversation_id),
                "item_id": hit.item_id,
                "created_at": hit.created_at,
                "type": hit.type,
                "role": hit.role,
                "origin": hit.origin,
                "snippet": hit.snippet,
            }
            if hit.sender_session_id is not None:
                entry["sender_session_id"] = hit.sender_session_id
            data.append(entry)
        return {
            "data": data,
            "has_more": has_more,
            "truncated": candidates_truncated or timed_out,
        }
