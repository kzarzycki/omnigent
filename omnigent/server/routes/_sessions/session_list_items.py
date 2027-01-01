"""Session-list rows built as plain dicts, without a Pydantic pass per row."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from omnigent.entities import CommentsFingerprint, Conversation
from omnigent.entities.permission import SessionPermission
from omnigent.server import session_pull_requests
from omnigent.server.auth import RESERVED_USER_PUBLIC, level_rank
from omnigent.server.client_capabilities import client_permission_level
from omnigent.server.routes._sessions.helpers import (
    _blocked_on_for,
    _owner_from_grants,
    _permission_level_from_grants,
    _read_state_entry,
    _recorded_token_count,
    _session_status_with_child_rollup,
)
from omnigent.server.schemas import SessionFamily
from omnigent.stores.conversation_store import PINNED_LABEL_KEY
from omnigent.stores.session_pull_request_store import SessionSummary, StoredPullRequest
from omnigent.util.session_lifecycle import labels_with_closed_status, title_without_closed_marker


def _dump_session_family_dict(
    family: SessionFamily,
    *,
    exclude_none: bool,
) -> dict[str, Any]:
    """Serialize :class:`SessionFamily` directly to a plain JSON-ready dict."""
    if not exclude_none:
        return {
            "id": family.id,
            "representative_id": family.representative_id,
            "representative_title": family.representative_title,
            "role_created": family.role_created,
            "pinned": family.pinned,
            "pinned_at": family.pinned_at,
        }
    out: dict[str, Any] = {
        "id": family.id,
        "role_created": family.role_created,
        "pinned": family.pinned,
    }
    if family.representative_id is not None:
        out["representative_id"] = family.representative_id
    if family.representative_title is not None:
        out["representative_title"] = family.representative_title
    if family.pinned_at is not None:
        out["pinned_at"] = family.pinned_at
    return out


def _dump_pull_request_summary_dict(
    entry: StoredPullRequest, *, exclude_none: bool
) -> dict[str, Any]:
    """Serialize a session's first PR as :class:`SessionPullRequestSummary` does."""
    summary = session_pull_requests.primary_summary(entry)
    if not exclude_none:
        return summary
    return {key: value for key, value in summary.items() if value is not None}


def _build_session_list_item_dict(
    conv: Conversation,
    *,
    agent_names_by_id: Mapping[str, str | None],
    grants: list[SessionPermission],
    user_id: str | None,
    user_is_admin: bool,
    permissions_enabled: bool,
    pending_count: int,
    child_session_ids: list[str],
    comments_fingerprint: CommentsFingerprint | None,
    harness: str | None = None,
    pull_requests: SessionSummary | None = None,
    family: SessionFamily | None = None,
    project_level: int | None = None,
    pending_revision: int = 0,
    runner_online: bool | None = None,
    host_online: bool | None = None,
    override_pending_elicitations_count: int | None = None,
    exclude_none: bool = True,
    include_search_snippet: bool = True,
) -> dict[str, Any]:
    """Build the JSON-ready dict for one :class:`SessionListItem` without Pydantic overhead.

    Matches :func:`_build_session_list_item` followed by ``model_dump(exclude_none=True)``
    (preserving explicit ``input_tokens``/``output_tokens`` keys for ``GET /v1/sessions``)
    or ``model_dump(exclude={"search_snippet"})`` (for ``WS /v1/sessions/updates``).
    """
    from omnigent.server.routes._sessions.orchestration import (
        _labels_for_viewer,
        _list_status_with_starting,
    )

    assert conv.agent_id is not None
    level = _permission_level_from_grants(user_id, grants, user_is_admin)
    if project_level is not None:
        level = project_level if level is None else max(level, project_level, key=level_rank)
    level = client_permission_level(level)
    owner = _owner_from_grants(grants) if permissions_enabled else None
    shared_with_others = (
        any(g.user_id not in (owner, RESERVED_USER_PUBLIC) for g in grants)
        if owner is not None and owner == user_id
        else None
    )
    viewer_last_seen, viewer_unread, viewer_read_state_revision = _read_state_entry(
        user_id, conv.id
    )
    labels = labels_with_closed_status(
        _labels_for_viewer(conv.labels, user_id), conv.title, conversation_id=conv.id
    )
    if family and family.pinned and family.representative_id == conv.id:
        labels[PINNED_LABEL_KEY] = family.pinned_at or "1"

    status = _list_status_with_starting(
        _session_status_with_child_rollup(conv.id, child_session_ids, conv.live_status),
        conv.id,
        conv.labels,
    )
    title = title_without_closed_marker(conv.title, conversation_id=conv.id)
    pending_elicitations_count = (
        override_pending_elicitations_count
        if override_pending_elicitations_count is not None
        else (
            max(pending_count, conv.pending_elicitation_count or 0)
            if conv.runner_id is not None
            else pending_count
        )
    )
    background_work_running = conv.background_work_running is True
    blocked_on = _blocked_on_for(conv.id, conv.blocked_on)
    comments_count = comments_fingerprint.count if comments_fingerprint else 0
    comments_updated_at = comments_fingerprint.last_updated_at if comments_fingerprint else None
    usage = conv.session_usage or {}
    input_tokens = _recorded_token_count(usage, "input_tokens")
    output_tokens = _recorded_token_count(usage, "output_tokens")
    agent_name = agent_names_by_id.get(conv.agent_id)
    family_dict = (
        _dump_session_family_dict(family, exclude_none=exclude_none)
        if family is not None
        else None
    )
    pr_dict = (
        _dump_pull_request_summary_dict(pull_requests.primary, exclude_none=exclude_none)
        if pull_requests is not None and pull_requests.primary is not None
        else None
    )
    additional_pull_requests = (
        (pull_requests.additional_numbers or None) if pull_requests else None
    )
    pull_requests_synced = pull_requests.synced if pull_requests else None

    if not exclude_none:
        out: dict[str, Any] = {
            "family": family_dict,
            "id": conv.id,
            "agent_id": conv.agent_id,
            "agent_name": agent_name,
            "harness": harness,
            "status": status,
            "created_at": conv.created_at,
            "updated_at": conv.updated_at,
            "title": title,
            "labels": labels,
            "runner_id": conv.runner_id,
            "host_id": conv.host_id,
            "runner_online": runner_online,
            "host_online": host_online,
            "reasoning_effort": conv.reasoning_effort,
            "permission_level": level,
            "owner": owner,
            "external_session_id": conv.external_session_id,
            "shared_with_others": shared_with_others,
            "pending_elicitations_count": pending_elicitations_count,
            "pending_elicitations_revision": pending_revision,
            "background_work_running": background_work_running,
            "background_work_lost_at": conv.background_work_lost_at,
            "blocked_on": blocked_on,
            "workspace": conv.workspace,
            "git_branch": conv.git_branch,
            "archived": conv.archived,
            "comments_count": comments_count,
            "comments_updated_at": comments_updated_at,
            "viewer_last_seen": viewer_last_seen,
            "viewer_unread": viewer_unread,
            "viewer_read_state_revision": viewer_read_state_revision,
            "parent_session_id": conv.parent_conversation_id,
            "project_id": conv.project_id,
            "pull_request": pr_dict,
            "additional_pull_request_numbers": additional_pull_requests,
            "pull_requests_synced": pull_requests_synced,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
        }
        if include_search_snippet:
            out["search_snippet"] = conv.search_snippet
        return out

    out = {
        "id": conv.id,
        "agent_id": conv.agent_id,
        "status": status,
        "created_at": conv.created_at,
        "updated_at": conv.updated_at,
        # The page rendered from models leaves these out too.
        "labels": {key: value for key, value in labels.items() if not key.startswith("_sa")},
        "pending_elicitations_count": pending_elicitations_count,
        "pending_elicitations_revision": pending_revision,
        "background_work_running": background_work_running,
        "archived": conv.archived,
        "comments_count": comments_count,
        "viewer_unread": viewer_unread,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
    }
    if family_dict is not None:
        out["family"] = family_dict
    if agent_name is not None:
        out["agent_name"] = agent_name
    if harness is not None:
        out["harness"] = harness
    if title is not None:
        out["title"] = title
    if conv.runner_id is not None:
        out["runner_id"] = conv.runner_id
    if conv.host_id is not None:
        out["host_id"] = conv.host_id
    if runner_online is not None:
        out["runner_online"] = runner_online
    if host_online is not None:
        out["host_online"] = host_online
    if conv.reasoning_effort is not None:
        out["reasoning_effort"] = conv.reasoning_effort
    if level is not None:
        out["permission_level"] = level
    if owner is not None:
        out["owner"] = owner
    if conv.external_session_id is not None:
        out["external_session_id"] = conv.external_session_id
    if shared_with_others is not None:
        out["shared_with_others"] = shared_with_others
    if conv.background_work_lost_at is not None:
        out["background_work_lost_at"] = conv.background_work_lost_at
    if blocked_on is not None:
        out["blocked_on"] = blocked_on
    if conv.workspace is not None:
        out["workspace"] = conv.workspace
    if conv.git_branch is not None:
        out["git_branch"] = conv.git_branch
    if comments_updated_at is not None:
        out["comments_updated_at"] = comments_updated_at
    if viewer_last_seen is not None:
        out["viewer_last_seen"] = viewer_last_seen
    if viewer_read_state_revision is not None:
        out["viewer_read_state_revision"] = viewer_read_state_revision
    if include_search_snippet and conv.search_snippet is not None:
        out["search_snippet"] = conv.search_snippet
    if conv.parent_conversation_id is not None:
        out["parent_session_id"] = conv.parent_conversation_id
    if conv.project_id is not None:
        out["project_id"] = conv.project_id
    if pr_dict is not None:
        out["pull_request"] = pr_dict
    if additional_pull_requests is not None:
        out["additional_pull_request_numbers"] = additional_pull_requests
    if pull_requests_synced is not None:
        out["pull_requests_synced"] = pull_requests_synced
    return out
