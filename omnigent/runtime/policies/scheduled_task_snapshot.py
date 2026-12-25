"""The stored task a ``sys_scheduled_task_update`` call changes, for its approval."""

from __future__ import annotations

import hashlib
import json
import logging

from omnigent.entities.scheduled_task import ScheduledTask
from omnigent.stores.conversation_store import ConversationStore

_logger = logging.getLogger(__name__)

# The settings the update tool can change, read off the stored task as they are.
_SNAPSHOT_FIELDS = (
    "id",
    "name",
    "prompt",
    "rrule",
    "agent_id",
    "timezone",
    "model_override",
    "reasoning_effort",
    "permission_mode",
    "archive_when_done",
    "finding_mode",
    "max_cost_usd",
    "session_mode",
    "session_id",
    "workspace",
    "base_branch",
    "host_id",
    "execution_target",
    "state",
    "project_id",
)


def session_owner(
    conversation_store: ConversationStore, *, conversation_id: str, root_conversation_id: str
) -> str | None:
    """The user a session acts for, read off its top-level session when it has no owner grant.

    :returns: The user id, or ``None`` for the local user or a session nobody owns.
    """
    from omnigent.server.auth import RESERVED_USER_LOCAL

    owner = conversation_store.get_session_owner(conversation_id, owner_only=True)
    if owner is None and root_conversation_id != conversation_id:
        owner = conversation_store.get_session_owner(root_conversation_id, owner_only=True)
    return None if owner == RESERVED_USER_LOCAL else owner


def task_settings(task: ScheduledTask) -> dict[str, object]:
    """The settings an update can change, as a review compares them."""
    from omnigent.server.routes.scheduled_task_permissions import without_legacy_sandbox_workspace
    from omnigent.server.scheduled.workflow_automations import saved_workflow_run

    task = without_legacy_sandbox_workspace(task)
    run = saved_workflow_run(task.prompt)
    settings: dict[str, object] = {name: getattr(task, name) for name in _SNAPSHOT_FIELDS}
    settings["mcp_services"] = list(task.mcp_services)
    # The prompt decides which workflow runs, as in the task the REST routes return.
    settings["workflow_id"] = run.workflow_id if run is not None else None
    settings["workflow_details"] = run.details if run is not None else ""
    return settings


def settings_digest(settings: dict[str, object]) -> str:
    """A digest that changes when any setting does.

    ``updated_at`` can't tell an edit: it has one-second resolution and moves when a run
    is recorded.
    """
    return hashlib.sha256(json.dumps(settings, sort_keys=True).encode()).hexdigest()


def load_owned_task_snapshot(
    scheduled_task_id: object,
    *,
    conversation_id: str,
    root_conversation_id: str,
    conversation_store: ConversationStore,
) -> dict[str, object] | None:
    """Read the stored task as a policy event carries it, if the session's owner owns it.

    Blocking store reads: call it off the event loop. Another user's task reads as
    absent, as it does on the REST routes, so its prompt can't leak onto an approval.

    :param scheduled_task_id: The ID the tool call names.
    :param conversation_id: The session making the call.
    :param root_conversation_id: That session's top-level session, whose owner a
        sub-agent without its own owner grant acts for.
    :param conversation_store: Store for the owner lookup.
    :returns: The task's settings, or ``None`` when there is none to compare with; the
        approval then asks without a diff.
    """
    from omnigent.runtime import get_scheduled_task_store
    from omnigent.server.proactive_agent import is_proactive_task
    from omnigent.server.routes.scheduled_task_permissions import owns_scheduled_task

    store = get_scheduled_task_store()
    if store is None or not isinstance(scheduled_task_id, str) or not scheduled_task_id:
        return None
    try:
        task = store.get(scheduled_task_id)
        if task is None or is_proactive_task(task):
            return None
        owner = session_owner(
            conversation_store,
            conversation_id=conversation_id,
            root_conversation_id=root_conversation_id,
        )
        if not owns_scheduled_task(task, owner):
            return None
        return task_settings(task)
    except Exception:
        # The approval still asks without the snapshot; failing here would refuse the call.
        _logger.warning("could not load the scheduled task under review", exc_info=True)
        return None
