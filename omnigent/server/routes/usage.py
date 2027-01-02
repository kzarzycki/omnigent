"""API route for the per-user LLM cost report (``omni usage``)."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Iterable, Iterator
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Query, Request

from omnigent._wrapper_labels import WRAPPER_LABEL_KEY
from omnigent.db.utils import shared_read_scope
from omnigent.entities import Agent, Conversation
from omnigent.errors import ErrorCode, OmnigentError, restart_on_stale_cursor
from omnigent.runtime.policies.builder import (
    _subtree_conversation_ids,
    _sum_subtree_usage,
    load_session_usage_and_tree,
)
from omnigent.server.auth import RESERVED_USER_LOCAL, AuthProvider
from omnigent.server.feature_flags import Feature, FeatureFlags, resolve_feature_flags
from omnigent.server.routes._agent_origin import require_agent_origin
from omnigent.server.routes._auth_helpers import require_user
from omnigent.server.routes._sessions import helpers as _session_helpers
from omnigent.server.routes._sessions.helpers import (
    _permission_level_from_grants,
    _resolve_harness_impl,
)
from omnigent.server.schemas import (
    ChildUsage,
    ChildUsageRequest,
    ChildUsageResponse,
    DailyCost,
    SessionUsage,
    UsageReport,
)
from omnigent.server.session_sharing import (
    factory_session_policy_enabled,
    project_policy_read_scope,
)
from omnigent.stores import ConversationStore, PermissionStore
from omnigent.util.uuid import normalize_uuid

# The daily rollup floor for an "all-time" sum: earlier than any real row, so
# ``sum_daily_cost`` with this lower bound totals every recorded day.
_EPOCH_DAY = "0000-00-00"


# Agents the current report preloaded in one read, so resolving each session's
# harness and model does not hit the agent store once per session.
_preloaded_agents: ContextVar[dict[str, Agent] | None] = ContextVar(
    "usage_preloaded_agents", default=None
)

_AGENT_READ_CHUNK = 500


def _add_preloaded_agents(conversations: Iterable[Conversation]) -> None:
    """Read the agents *conversations* are bound to that the active map lacks."""
    from omnigent.runtime._globals import _agent_store

    agents = _preloaded_agents.get()
    if agents is None or _agent_store is None:
        return
    missing = sorted(
        {conv.agent_id for conv in conversations if conv.agent_id is not None} - agents.keys()
    )
    for start in range(0, len(missing), _AGENT_READ_CHUNK):
        agents.update(_agent_store.get_many(missing[start : start + _AGENT_READ_CHUNK]))


@contextmanager
def _preload_agents(conversations: Iterable[Conversation]) -> Iterator[None]:
    """
    Read every agent the given conversations are bound to in a few queries.

    While active, :func:`_resolve_session_harness` and :func:`_resolve_llm_model`
    take agents from this map instead of one store read per session; rows found
    later (see :func:`_add_preloaded_agents`) extend it. Without a runtime agent
    store the resolvers keep their own lookup.
    """
    from omnigent.runtime._globals import _agent_store

    token = _preloaded_agents.set({} if _agent_store is not None else None)
    try:
        _add_preloaded_agents(conversations)
        yield
    finally:
        _preloaded_agents.reset(token)


def _resolve_llm_model(conv: Conversation) -> str | None:
    """Resolve a session's LLM model from its bound agent, using preloaded agents."""
    return _session_helpers._resolve_llm_model(conv, agents_by_id=_preloaded_agents.get())


def _utc_today() -> str:
    """Return the current UTC calendar day as ``"YYYY-MM-DD"``."""
    from omnigent.db.utils import now_epoch

    return datetime.fromtimestamp(now_epoch(), tz=UTC).date().isoformat()


def _day_offset(day_utc: str, *, days: int) -> str:
    """Return the UTC day *days* before *day_utc*, as ``"YYYY-MM-DD"``."""
    base = datetime.strptime(day_utc, "%Y-%m-%d").replace(tzinfo=UTC)
    return (base - timedelta(days=days)).date().isoformat()


# Distinct child runs kept per session. A run's entry is ~250 bytes of JSON, so this
# keeps the ``session_usage`` column far below its size limit.
MAX_CHILD_USAGE_PER_SESSION = 100


def _child_usage_entries(
    tree: list[Conversation],
    conversation_id: str,
) -> list[ChildUsage]:
    """
    List the child runs recorded under a session and its sub-agent sessions.

    :param tree: The spawn tree already loaded for the report.
    :param conversation_id: The listed session; its subtree is read.
    :returns: Entries ordered by session then key; malformed ones are skipped.
    """
    subtree_ids = _subtree_conversation_ids(tree, conversation_id)
    entries: list[ChildUsage] = []
    for member in sorted(tree, key=lambda conv: conv.id):
        children = member.session_usage.get("child_usage")
        if member.id not in subtree_ids or not isinstance(children, dict):
            continue
        for key in sorted(children):
            entry = children[key]
            if not isinstance(entry, dict):
                continue
            try:
                entries.append(ChildUsage(**{**entry, "key": key, "session_id": member.id}))
            except ValueError:
                continue
    return entries


def _price_child_run(body: ChildUsageRequest) -> float | None:
    """
    Price a child run: the CLI's own cost, else the catalog price of its tokens.

    :param body: The validated report.
    :returns: USD, or ``None`` when the CLI gave no cost and no price is known
        for the model (or its input / output split is missing).
    """
    if body.cost_usd is not None:
        return body.cost_usd
    if not body.model or body.input_tokens is None or body.output_tokens is None:
        return None
    from omnigent.llms.context_window import (
        compute_llm_cost,
        fetch_model_pricing_with_provider,
    )
    from omnigent.onboarding.provider_config import load_config

    pricing = fetch_model_pricing_with_provider(
        body.model, provider_config=load_config(), harness=body.harness
    )
    if pricing is None:
        return None
    cost = compute_llm_cost(
        {"input_tokens": body.input_tokens, "output_tokens": body.output_tokens}, pricing
    )
    return cost if math.isfinite(cost) and cost >= 0 else None


_TOKEN_BUCKET_KEYS = ("input_tokens", "output_tokens", "cache_read_input_tokens")


def _session_models(usage: dict[str, Any]) -> dict[str, float | None]:
    """
    Project a session's ``by_model`` map into a ``{model_id: cost_usd}`` dict.

    Mirrors the web session sidebar's per-model list: each model's recorded
    cost, keyed by the raw harness model id, shown faithfully. A model with
    recorded tokens but no price maps to ``None`` (unpriced, not free); a
    model with neither is omitted. NOT guaranteed to sum to the session's
    ``total_cost_usd`` — see :class:`SessionUsage`.

    :param usage: A subtree-summed ``session_usage`` dict.
    :returns: Per-model cost map (empty when no per-model cost was recorded).
    """
    by_model = usage.get("by_model")
    if not isinstance(by_model, dict):
        return {}
    models: dict[str, float | None] = {}
    for name, bucket in by_model.items():
        if not isinstance(bucket, dict):
            continue
        if "total_cost_usd" not in bucket:
            if any(bucket.get(key) for key in _TOKEN_BUCKET_KEYS):
                models[str(name)] = None
            continue
        try:
            models[str(name)] = float(bucket["total_cost_usd"])
        except (TypeError, ValueError):
            continue
    return models


def _collect_other_harnesses(
    primary: str | None,
    tree: list[Conversation],
    root_id: str,
) -> list[str] | None:
    """Distinct harnesses used by sub-agents, excluding the primary."""
    seen: set[str] = set()
    for conv in tree:
        if conv.id == root_id:
            continue
        h = _resolve_session_harness(conv)
        if h and h != primary:
            seen.add(h)
    return sorted(seen) if seen else None


def _resolve_session_harness(conv: Conversation) -> str | None:
    """
    Best-effort harness resolution for the usage report.

    Checks, in order: (1) per-session harness override, (2) the
    ``omnigent.wrapper`` label stamped at creation by native wrappers,
    (3) agent-spec resolution via the runtime (works when the server has
    a live agent cache). Returns a display-friendly name or ``None``.
    """
    if conv.harness_override:
        return conv.harness_override
    wrapper = conv.labels.get(WRAPPER_LABEL_KEY)
    if wrapper:
        # Strip the "-ui" suffix for display: "claude-code-native-ui" → "claude-code-native"
        return wrapper.removesuffix("-ui") if wrapper.endswith("-ui") else wrapper
    return _resolve_harness_impl(conv, agents_by_id=_preloaded_agents.get())


def _session_cost(usage: dict[str, Any]) -> float | None:
    """
    Read a session's authoritative cumulative cost, or ``None`` when unpriced.

    ``total_cost_usd`` is present only on priced sessions (the "priced ⟺ key
    present" contract); an absent or malformed value reads as ``None``, so an
    unpriced session is not shown as $0.
    """
    if "total_cost_usd" not in usage:
        return None
    try:
        return float(usage["total_cost_usd"])
    except (TypeError, ValueError):
        return None


_TREE_PAGE_SIZE = 500


def _load_trees_by_root(
    conversation_store: ConversationStore,
    root_ids: list[str],
) -> dict[str, list[Conversation]]:
    """
    Load the spawn trees of many roots in a few reads instead of one per root.

    :param conversation_store: Store to read from.
    :param root_ids: Tree roots, e.g. one listing page's sessions.
    :returns: Every conversation (archived included) grouped by root id.
    """
    trees: dict[str, list[Conversation]] = {root_id: [] for root_id in root_ids}
    after: str | None = None
    while root_ids:
        page = conversation_store.list_conversations(
            limit=_TREE_PAGE_SIZE,
            after=after,
            kind=None,
            root_conversation_ids=root_ids,
            include_archived=True,
        )
        for tree_conv in page.data:
            trees.setdefault(tree_conv.root_conversation_id, []).append(tree_conv)
        if not page.has_more or page.last_id is None:
            break
        after = page.last_id
    return trees


def _without_project_hidden_rows(
    conversations: list[Conversation],
    user_id: str,
    permission_store: PermissionStore,
    conversation_store: ConversationStore,
    user_is_admin: bool | None,
) -> tuple[list[Conversation], bool | None]:
    """Drop the page's rows a live Factory project's ACL hides from *user_id*.

    Usage rows are top-level, so each is its own ACL root, and every row carries the
    caller's own grant. Rows outside live Factory projects keep main's grants.

    :param user_is_admin: The caller's admin flag, if this report already read it.
    :returns: The kept rows, and the admin flag once a live project needed it.
    """
    from omnigent.server.routes.sessions.routes_core import _project_acl_levels

    # One bounded read: the page's project rows serve the live check and the ACL.
    with project_policy_read_scope():
        live = permission_store.factory_projects(
            [conv.project_id for conv in conversations if conv.project_id]
        )
        checked = [conv for conv in conversations if conv.project_id in live]
        # The project ACL never hides a session from an admin; ask only once a row needs it.
        if checked and user_is_admin is None:
            user_is_admin = permission_store.is_admin(user_id)
        if user_is_admin:
            return conversations, user_is_admin
        grants = permission_store.list_for_sessions([conv.id for conv in checked], user_id=user_id)
        restricted, project_levels = _project_acl_levels(
            user_id,
            checked,
            grants,
            False,
            permission_store,
            conversation_store,
            follow_project_acl=True,
        )
    return [
        conv
        for conv in conversations
        if conv.id not in restricted
        or conv.id in project_levels
        or _permission_level_from_grants(user_id, grants.get(conv.id, []), False) is not None
    ], user_is_admin


@restart_on_stale_cursor
def _build_usage_report(
    conversation_store: ConversationStore,
    user_id: str | None,
    *,
    permission_store: PermissionStore | None = None,
    include_page_details: bool = False,
    days: int | None = None,
) -> UsageReport:
    """
    Build the usage report: a daily-rollup cost summary plus session detail.

    A session deleted while the detail enumeration is paging invalidates the
    page cursor; the whole report is rebuilt (via
    :func:`restart_on_stale_cursor`) so the detail list is never silently
    truncated.

    The summary (today / last 7 days / last 30 days / all-time) is summed
    from the per-user daily-cost rollup (``user_daily_cost``), which
    attributes spend to the UTC day it occurred on — so the windows reflect
    when spend actually happened, not merely a session's last-activity time.

    The per-session detail is a separate view over each top-level session's
    cumulative ``session_usage`` (rolled up across its sub-agent subtree via
    :func:`load_session_usage_and_tree`), newest activity first, carrying the
    authoritative session cost and the per-model breakdown. Live Factory project
    access applies to each page before any session usage is read.

    :param conversation_store: Store to read the rollup and sessions from.
    :param user_id: The caller / ACL scope. ``None`` in single-user mode maps
        to the reserved local owner the daily rollup and grants are keyed by.
    :param permission_store: Session grants, for live Factory project access.
        ``None`` keeps every listed session.
    :param include_page_details: Populate the timeline and display metadata
        used only by the release-gated web Usage page.
    :param days: Restrict the per-session detail to sessions active within the
        last *days* UTC calendar days (today included); ``None`` lists every
        session. The listing is newest-activity-first, so paging stops at the
        first session older than the window instead of reading every tree.
    :returns: The populated :class:`UsageReport`.
    """
    # The daily rollup and session-permission grants key spend by the resolved
    # owner, which is the reserved local sentinel in single-user mode (where
    # require_user yields None). Map None -> "local" so the summary reads the
    # same rows the write path recorded.
    rollup_user = user_id if user_id is not None else RESERVED_USER_LOCAL

    today = _utc_today()
    cost_today = conversation_store.sum_daily_cost(rollup_user, today)
    cost_7d = conversation_store.sum_daily_cost(rollup_user, _day_offset(today, days=6))
    cost_30d = conversation_store.sum_daily_cost(rollup_user, _day_offset(today, days=29))
    total = conversation_store.sum_daily_cost(rollup_user, _EPOCH_DAY)

    cutoff_epoch: int | None = None
    if days is not None:
        window_start = _day_offset(today, days=days - 1)
        cutoff_epoch = int(
            datetime.strptime(window_start, "%Y-%m-%d").replace(tzinfo=UTC).timestamp()
        )

    sessions: list[SessionUsage] = []
    after: str | None = None
    window_exhausted = False
    user_is_admin: bool | None = None
    while not window_exhausted:
        page = conversation_store.list_conversations(
            limit=200,
            after=after,
            accessible_by=user_id,
            has_agent_id=True,
            kind="default",
            order="desc",
            sort_by="updated_at",
        )
        # Newest first: the window ends at the first older row, and nothing
        # past it needs its tree read.
        in_window = page.data
        if cutoff_epoch is not None:
            for position, conv in enumerate(page.data):
                if conv.updated_at < cutoff_epoch:
                    in_window = page.data[:position]
                    window_exhausted = True
                    break
        if (
            user_id is not None
            and permission_store is not None
            and factory_session_policy_enabled()
            and any(conv.project_id for conv in in_window)
        ):
            # One checkout for the added reads.
            with shared_read_scope():
                in_window, user_is_admin = _without_project_hidden_rows(
                    in_window, user_id, permission_store, conversation_store, user_is_admin
                )
        trees = _load_trees_by_root(
            conversation_store,
            [conv.root_conversation_id for conv in in_window],
        )
        page_conversations = [
            *in_window,
            *(member for tree in trees.values() for member in tree),
        ]
        with _preload_agents(page_conversations) if include_page_details else nullcontext():
            for conv in in_window:
                if conv.agent_id is None:
                    continue
                # One batched read covers the whole page's trees. A row missing
                # from its tree (deleted and recreated mid-request) falls back to
                # the verified per-session load.
                tree = trees.get(conv.root_conversation_id, [])
                if any(member.id == conv.id for member in tree):
                    usage = _sum_subtree_usage(tree, conv.id)
                else:
                    usage, tree = load_session_usage_and_tree(conv.id, conversation_store)
                    _add_preloaded_agents(tree)
                primary_harness = _resolve_session_harness(conv) if include_page_details else None
                other_harnesses = (
                    _collect_other_harnesses(primary_harness, tree, conv.id)
                    if include_page_details
                    else None
                )
                sessions.append(
                    SessionUsage(
                        id=conv.id,
                        created_at=conv.created_at,
                        updated_at=conv.updated_at,
                        title=conv.title,
                        cost_usd=_session_cost(usage),
                        models=_session_models(usage),
                        harness=primary_harness,
                        other_harnesses=other_harnesses,
                        llm_model=(
                            conv.model_override or _resolve_llm_model(conv)
                            if include_page_details
                            else None
                        ),
                        agent_name=conv.sub_agent_name if include_page_details else None,
                        child_usage=_child_usage_entries(tree, conv.id),
                    )
                )
        if not page.has_more:
            break
        after = page.last_id

    daily_costs_raw = (
        conversation_store.list_daily_costs(rollup_user, _EPOCH_DAY)
        if include_page_details
        else []
    )

    return UsageReport(
        cost_today=cost_today,
        cost_last_7d=cost_7d,
        cost_last_30d=cost_30d,
        total_cost_usd=total,
        daily_costs=[DailyCost(day=d, cost_usd=c) for d, c in daily_costs_raw],
        sessions=sessions,
    )


def create_usage_router(
    conversation_store: ConversationStore,
    *,
    auth_provider: AuthProvider | None = None,
    permission_store: PermissionStore | None = None,
    feature_flags: FeatureFlags | None = None,
) -> APIRouter:
    """
    Create the per-user usage-report router.

    The report is user-scoped, not session-scoped, so it lives in its own
    router rather than under the sessions router.

    :param conversation_store: Store for the daily rollup and session reads.
    :param auth_provider: Auth provider for user identity. ``None`` disables
        auth (single-user / local mode).
    :param permission_store: Session grants, so live Factory project access
        applies before per-session usage is returned.
    :param feature_flags: Immutable deployment release-feature snapshot.
        When omitted, resolves ``OMNIGENT_FEATURES`` at router construction.
    :param permission_store: Permission store the child-usage route checks
        the calling session's owner against; ``None`` when auth is off.
    :returns: The configured router (mounted under ``/v1``).
    """
    flags = feature_flags or resolve_feature_flags()
    router = APIRouter()

    @router.get("/usage", response_model=UsageReport)
    async def get_usage(
        request: Request,
        days: int | None = Query(
            default=None,
            ge=1,
            le=3650,
            description="Only list sessions active in the last N UTC days.",
        ),
    ) -> UsageReport:
        """
        Aggregate the calling user's LLM spend across their sessions.

        require_user, not get_user_id: the aggregation scopes to the caller,
        so a request slipping through as ``None`` in multi-user mode would
        read another scope. Fail closed with 401 instead (``user_id`` is
        ``None`` only when auth is disabled — the single-user / local case).
        """
        user_id = require_user(request, auth_provider)
        return await asyncio.to_thread(
            _build_usage_report,
            conversation_store,
            user_id,
            permission_store=permission_store,
            include_page_details=flags.enabled(Feature.USAGE_PAGE),
            days=days,
        )

    @router.post("/sessions/{session_id}/child-usage", response_model=ChildUsageResponse)
    async def post_child_usage(
        session_id: str, request: Request, body: ChildUsageRequest
    ) -> ChildUsageResponse:
        """
        Record a child CLI run's usage under its parent session.

        A cloud session's agent can run a CLI (``codex``, ``agy``) as a child
        process whose tokens Omnigent never sees. The session's own runner
        reports them here; ``GET /v1/usage`` lists each under the parent as a
        ``child_usage`` entry, apart from the parent's own ``cost_usd`` and
        ``models`` rows. A child run is not added to the user's daily-cost
        rollup either.

        **Path.** ``POST /v1/sessions/{session_id}/child-usage``: the parent
        session's id (bare hex, as in the session's own routes).

        **Auth.** The session's own runner credentials, as for the Inbox post:
        the ``X-Omnigent-Orchestration-Source`` header must name ``{session_id}``, and
        the runner tunnel token must be the one that session is bound to. A
        session can therefore post only for itself; another session's id, a
        missing or wrong token or a header naming a different session is 403.
        With auth on, the caller must also own the session.

        **Body** (JSON; unknown fields are 422):

        - ``key`` (required): idempotency key for the child run, 1-64 chars of
          ``[A-Za-z0-9._:-]``. A repeated key replaces its entry, so a retried
          post counts once; use a new key for each run.
        - ``harness`` (required): the CLI, e.g. ``"codex"``.
        - ``model``: the model it ran.
        - ``input_tokens``, ``output_tokens``: when known; ``total_tokens``: when
          that is all the CLI prints. At least one of the three counts or
          ``cost_usd`` is required.
        - ``cost_usd``: the cost the CLI printed, used as given. Otherwise,
          when ``model`` and both input and output counts are given, the server
          prices them with the same catalog / provider pricing as session
          turns. With no price the entry's ``cost_usd`` is ``null`` (unpriced,
          not free).

        **Response** (200): ``{"object": "child_usage", "session_id": "<id>",
        "child": {key, harness, model, input_tokens, output_tokens,
        total_tokens, cost_usd}, "replaced": <bool>}``. ``total_tokens`` is
        input + output when both were sent without a total, else as sent
        (``null`` when absent). 404 for an unknown session;
        409 when the session already holds
        :data:`MAX_CHILD_USAGE_PER_SESSION` other runs.
        """
        owner = require_user(request, auth_provider)
        local_owner = owner if owner is not None else RESERVED_USER_LOCAL
        source_id = await asyncio.to_thread(
            lambda: require_agent_origin(
                request,
                action="Child usage posts",
                owner=local_owner,
                auth_provider=auth_provider,
                conversation_store=conversation_store,
                permission_store=permission_store,
                required=True,
            )
        )
        assert source_id is not None  # required=True never skips verification
        if source_id != normalize_uuid(session_id):
            raise OmnigentError(
                "Child usage posts are only accepted for the calling session",
                code=ErrorCode.FORBIDDEN,
            )
        cost = await asyncio.to_thread(_price_child_run, body)
        total = body.total_tokens
        if total is None and body.input_tokens is not None and body.output_tokens is not None:
            total = body.input_tokens + body.output_tokens
        child = ChildUsage(
            key=body.key,
            harness=body.harness,
            model=body.model,
            input_tokens=body.input_tokens,
            output_tokens=body.output_tokens,
            total_tokens=total,
            cost_usd=cost,
        )
        replaced = await asyncio.to_thread(
            lambda: conversation_store.record_child_usage(
                source_id,
                body.key,
                child.model_dump(exclude={"key", "session_id"}),
                max_entries=MAX_CHILD_USAGE_PER_SESSION,
            )
        )
        if replaced is None:
            if await asyncio.to_thread(conversation_store.get_conversation, source_id) is None:
                raise OmnigentError("session not found", code=ErrorCode.NOT_FOUND)
            raise OmnigentError(
                f"a session records at most {MAX_CHILD_USAGE_PER_SESSION} child runs",
                code=ErrorCode.CONFLICT,
            )
        return ChildUsageResponse(session_id=source_id, child=child, replaced=replaced)

    return router
