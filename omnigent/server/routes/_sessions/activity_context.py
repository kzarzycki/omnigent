"""Who a session works for: the role, repo and pull request its activity is counted under."""

from __future__ import annotations

import logging
from collections.abc import Iterator

from omnigent.entities import Conversation
from omnigent.runtime import usage_metrics
from omnigent.server.managed_hosts import read_managed_repo_workspaces
from omnigent.server.routes._host_worktree import (
    WORKSPACE_REPO_LABEL_KEY,
    learn_repo,
    learned_project_repo,
    learned_workspace_repo,
)
from omnigent.stores.conversation_store import SCHEDULED_TASK_RUN_LABEL_KEY, ConversationStore

_logger = logging.getLogger(__name__)

# Roles a session can be given by label; any other label value is kept as the session's own.
_ROLE_INTERACTIVE = "interactive"
_ROLE_SUBAGENT = "subagent"
_ROLE_CRON = "cron"


def _resolve_role(conv: Conversation) -> str:
    """
    The session's telemetry role: its ``omni.role`` label, else what its row shows.

    :returns: The label (e.g. ``"lead"``, ``"worker"``, ``"verifier"``, ``"pm"``, ``"cos"``), else
        ``"cron"`` for a scheduled run, ``"subagent"`` for a child session, else
        ``"interactive"``, so the role is never ``"other"`` for a session that exists.
    """
    labels = conv.labels or {}
    label = (labels.get("omni.role") or "").strip()
    if label:
        return label
    if SCHEDULED_TASK_RUN_LABEL_KEY in labels:
        return _ROLE_CRON
    if getattr(conv, "parent_conversation_id", None):
        return _ROLE_SUBAGENT
    return _ROLE_INTERACTIVE


def _resolve_repo(conv: Conversation) -> str:
    """
    The session's ``owner/name``: its own (:func:`_resolve_own_repo`), else the nearest
    ancestor's, else the root session's, so a child is attributed like the session it works for.

    A bare name, or a repo only guessed from the project's other sessions, doesn't end the
    walk: it is returned when no session up the chain knows better, a guessed ``owner/name``
    before a bare name.
    """
    fallback = ""
    for node in _session_lineage(conv):
        repo, guessed = _resolve_own_repo(node)
        canonical = "/" in repo
        if canonical and not guessed:
            return repo
        if not fallback or (canonical and "/" not in fallback):
            fallback = repo
    return fallback


def _session_lineage(conv: Conversation) -> Iterator[Conversation]:
    """The session, its ancestors nearest first, then its root, each read only when asked for."""
    from omnigent.runtime import _globals

    store = _globals._conversation_store
    seen = {getattr(conv, "id", None)}
    node: Conversation | None = conv
    while node is not None:
        yield node
        parent_id = getattr(node, "parent_conversation_id", None)
        node = None
        if store is not None and parent_id and parent_id not in seen:
            seen.add(parent_id)
            try:
                node = store.get_conversation(parent_id)
            except Exception:  # noqa: BLE001 - best effort: telemetry never fails on a lookup
                node = None
    # A broken parent chain still leaves the root to ask.
    root_id = getattr(conv, "root_conversation_id", None)
    if store is None or not root_id or root_id in seen:
        return
    try:
        root = store.get_conversation(root_id)
    except Exception:  # noqa: BLE001 - best effort, as above
        return
    if root is not None:
        yield root


def _resolve_own_repo(conv: Conversation) -> tuple[str, bool]:
    """
    The repo the session's own row names: ``omni.repo``, else the ``omni.pr`` or
    ``omni.active_pr`` prefix, else the workspace when it is a repository URL, else the
    ``origin`` its host reported (:data:`WORKSPACE_REPO_LABEL_KEY`) or, failing that, the one
    read from a checkout on this machine, else the one learned for its host workspace, else
    the project (:func:`_resolve_project_repo`).

    :returns: The repo, and whether it is only a guess from the project.
    """
    labels = conv.labels or {}
    workspace = getattr(conv, "workspace", None)
    host_id = getattr(conv, "host_id", None)
    named = (
        (labels.get("omni.repo") or "").strip()
        or usage_metrics.repo_from_pr(labels.get("omni.pr"))
        or usage_metrics.repo_from_pr(labels.get("omni.active_pr"))
        or usage_metrics.repo_from_workspace(
            next(iter(read_managed_repo_workspaces(labels)), None)
        )
        or usage_metrics.repo_from_workspace(workspace)
    )
    if named:
        return named, False
    origin = (
        labels.get(WORKSPACE_REPO_LABEL_KEY) or ""
    ).strip() or usage_metrics.repo_from_git_origin(workspace)
    if origin:
        learn_repo(
            host_id=host_id,
            workspace=workspace,
            project_id=getattr(conv, "project_id", None),
            repo=origin,
        )
        return origin, False
    learned = learned_workspace_repo(host_id, workspace)
    if learned:
        return learned, False
    return _resolve_project_repo(conv)


def _resolve_project_repo(conv: Conversation) -> tuple[str, bool]:
    """
    The repo of the session's project: its default workspace's, else the one learned from
    the project's sessions, else the project's name.

    The name is normalized without a ``/``, so it never reads as an ``owner/name``.
    ``""`` for a session with no project.

    :returns: The repo, and whether it is only a guess.
    """
    from omnigent.runtime import _globals

    store = _globals._project_store
    project_id = getattr(conv, "project_id", None)
    if not project_id or store is None:
        return "", True
    workspace = store.get_workspace(project_id)
    configured = usage_metrics.repo_from_workspace(
        workspace
    ) or usage_metrics.repo_from_git_origin(workspace)
    if configured:
        return configured, False
    learned = learned_workspace_repo(
        getattr(conv, "host_id", None), workspace
    ) or learned_project_repo(project_id)
    return learned or usage_metrics.repo_from_project_name(store.get_name(project_id)), True


def _resolve_active_pr(conv: Conversation) -> str:
    """
    The one PR the session works on: its ``omni.active_pr`` label, else a lone ``omni.pr``, else
    the parent's ``omni.active_pr`` (a child inherits it), else the last PR of a list.

    A lead's ``omni.pr`` can list many PRs and be cut at the label limit; this is always one.
    """
    from omnigent.runtime import _globals

    labels = conv.labels or {}
    own = (labels.get("omni.active_pr") or "").strip()
    if own:
        return own
    prs = [p.strip() for p in (labels.get("omni.pr") or "").split(",") if p.strip()]
    if len(prs) == 1:
        return prs[0]
    parent_id = getattr(conv, "parent_conversation_id", None)
    if parent_id and _globals._conversation_store is not None:
        try:
            parent = _globals._conversation_store.get_conversation(parent_id)
        except Exception:  # noqa: BLE001 - best effort: telemetry never fails on a lookup
            parent = None
        if parent is not None:
            inherited = ((parent.labels or {}).get("omni.active_pr") or "").strip()
            if inherited:
                return inherited
    return prs[-1] if prs else ""


def _activity_span_attrs(conv: Conversation, names: dict[str, str | None]) -> dict[str, str]:
    attrs: dict[str, str] = {}
    root_id = getattr(conv, "root_conversation_id", None)
    if root_id:
        attrs["omnigent.root_session.id"] = root_id
    pr = names.get("pr") or (conv.labels or {}).get("omni.pr")
    if pr:
        attrs["omnigent.pr"] = pr
    active_pr = names.get("active_pr") or _resolve_active_pr(conv)
    if active_pr:
        attrs["omnigent.active_pr"] = active_pr
    return attrs


def _record_usage_snapshot_best_effort(
    conversation_store: ConversationStore,
    session_id: str,
    *,
    response_id: str | None = None,
    model: str | None = None,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cache_read_input_tokens: int = 0,
    cache_creation_input_tokens: int = 0,
    reasoning_output_tokens: int = 0,
    cost_usd: float | None = None,
    context_tokens: int | None = None,
    context_window: int | None = None,
    cumulative_cost_usd: float | None = None,
    source: str,
) -> None:
    record_fn = getattr(conversation_store, "record_usage_snapshot", None)
    if not callable(record_fn):
        return
    try:
        record_fn(
            session_id,
            response_id=response_id,
            model=model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_read_input_tokens=cache_read_input_tokens,
            cache_creation_input_tokens=cache_creation_input_tokens,
            reasoning_output_tokens=reasoning_output_tokens,
            cost_usd=cost_usd,
            context_tokens=context_tokens,
            context_window=context_window,
            cumulative_cost_usd=cumulative_cost_usd,
            source=source,
        )
    except Exception:
        _logger.warning(
            "Failed to persist usage snapshot for session=%s",
            session_id,
            exc_info=True,
        )


def _backfill_usage_snapshot_context_best_effort(
    conversation_store: ConversationStore,
    session_id: str,
    *,
    context_tokens: int | None,
    context_window: int | None,
) -> None:
    backfill_fn = getattr(conversation_store, "backfill_latest_usage_snapshot_context", None)
    if not callable(backfill_fn):
        return
    try:
        backfill_fn(
            session_id,
            context_tokens=context_tokens,
            context_window=context_window,
        )
    except Exception:
        _logger.warning(
            "Failed to backfill usage snapshot context for session=%s",
            session_id,
            exc_info=True,
        )
