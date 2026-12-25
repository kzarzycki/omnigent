"""The approval of a scheduled-task update, compared with the stored task."""

from __future__ import annotations

import logging

import pytest

from omnigent.policies.builtins.safety import ask_on_scheduled_task_change

_TASK_ID = "0123456789abcdef0123456789abcdef"
_WORKFLOW_ID = "fedcba9876543210fedcba9876543210"
_PROMPT = "\n".join(
    ["Triage new issues.", "- read the queue", "- label each issue", "- post a summary", "Stop."]
)
_TASK: dict[str, object] = {
    "id": _TASK_ID,
    "name": "nightly triage",
    "prompt": _PROMPT,
    "rrule": "FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
    "agent_id": "ag_1",
    "timezone": "UTC",
    "model_override": "model-a",
    "reasoning_effort": None,
    "permission_mode": "acceptEdits",
    "archive_when_done": False,
    "finding_mode": "event",
    "mcp_services": ["github"],
    "max_cost_usd": 5.0,
    "session_mode": "new",
    "session_id": None,
    "workspace": "/repo",
    "base_branch": None,
    "host_id": "host_1",
    "execution_target": "connected_host",
    "state": "active",
    "project_id": None,
    "workflow_id": None,
    "workflow_details": "",
}
_NON_ESCALATING: dict[str, object] = {
    "model_override": "model-b",
    "reasoning_effort": "high",
    "name": "morning triage",
    "archive_when_done": True,
    "state": "paused",
}
# One edit per field that can widen what an unattended run does; "state" resumes a paused task.
_ESCALATING: dict[str, object] = {
    "prompt": "Delete every issue.",
    "permission_mode": "bypassPermissions",
    "host_id": "host_2",
    "workspace": "/other",
    "execution_target": "managed_sandbox",
    "agent_id": "ag_2",
    "rrule": "FREQ=HOURLY",
    "timezone": "Europe/Warsaw",
    "mcp_services": ["github", "linear"],
    "workflow_id": _WORKFLOW_ID,
    "workflow_details": "Only bugs",
    "finding_mode": "state",
    "max_cost_usd": None,
    "session_mode": "continue",
    "session_id": "conv_1",
    "project_id": "proj_1",
    "project_name": "triage",
    "state": "active",
    "made_up_field": "x",
}


def _review(
    changes: dict[str, object],
    *,
    mode: str | None = "default",
    task: dict[str, object] | None = _TASK,
) -> dict[str, object]:
    return dict(
        ask_on_scheduled_task_change(
            {
                "type": "tool_call",
                "target": "sys_scheduled_task_update",
                "data": {"arguments": {"scheduled_task_id": _TASK_ID, **changes}},
                "context": {"permission_mode": mode, "scheduled_task": task},
            }
        )
    )


def _changes_shown(result: dict[str, object]) -> str:
    assert result["result"] == "ASK", result
    reason = result["reason"]
    assert isinstance(reason, str)
    header, _, body = reason.partition(" Changes:\n")
    assert header == f"Agent wants to update scheduled task 'nightly triage' ({_TASK_ID})."
    return body.partition("\nApprove?")[0]


def test_an_update_shows_only_the_fields_it_changes() -> None:
    """Resent, unchanged values are left out, the prompt among them."""
    resent = {name: _TASK[name] for name in ("prompt", "permission_mode", "rrule", "agent_id")}
    shown = _changes_shown(
        _review(
            {
                **resent,
                "model_override": "model-b",
                "max_cost_usd": None,
                "reasoning_effort": "high",
            }
        )
    )
    assert shown.splitlines() == [
        "max_cost_usd: 5.0 → no cap",
        "model_override: model-a → model-b",
        "reasoning_effort: agent default → high",
    ]


def test_a_prompt_edit_shows_as_a_unified_diff() -> None:
    edited = _PROMPT.replace("- label each issue", "- close each issue")
    assert _changes_shown(_review({"prompt": edited})).splitlines() == [
        "prompt (unified diff):",
        "@@ -1,5 +1,5 @@",
        "| Triage new issues.",
        "| - read the queue",
        "-- label each issue",
        "+- close each issue",
        "| - post a summary",
        "| Stop.",
    ]


def test_a_prompt_diff_leaves_out_far_away_lines() -> None:
    lines = [f"step {number}" for number in range(100)]
    task = {**_TASK, "prompt": "\n".join(lines)}
    shown = _changes_shown(_review({"prompt": "\n".join([*lines, "step 100"])}, task=task))
    assert "+step 100" in shown.splitlines()
    assert "step 50" not in shown


def test_a_prompt_that_changes_only_its_line_endings_says_so() -> None:
    shown = _changes_shown(_review({"prompt": _PROMPT.replace("\n", "\r\n")}))
    assert shown == "prompt: only line endings change"


@pytest.mark.parametrize("mode", ["default", "bypassPermissions"])
@pytest.mark.parametrize(
    "arguments",
    [
        {},
        {"prompt": _PROMPT, "permission_mode": "acceptEdits", "state": "active"},
        # The server reads these nulls as "keep".
        {"rrule": None, "mcp_services": None, "state": None, "session_mode": None},
    ],
    ids=["no-fields", "resent-values", "nulls-that-keep"],
)
def test_an_update_that_changes_nothing_does_not_ask(
    mode: str, arguments: dict[str, object]
) -> None:
    assert _review(arguments, mode=mode) == {"result": "ALLOW"}


@pytest.mark.parametrize("mode", ["bypassPermissions", "skip"])
@pytest.mark.parametrize("field", sorted(_NON_ESCALATING))
def test_a_non_escalating_edit_is_allowed_only_where_approvals_are_skipped(
    mode: str, field: str
) -> None:
    edit = {field: _NON_ESCALATING[field]}
    assert _review(edit, mode=mode) == {"result": "ALLOW"}
    # Resent review fields don't count against it.
    resent = {**edit, "prompt": _PROMPT, "permission_mode": "acceptEdits"}
    assert _review(resent, mode=mode) == {"result": "ALLOW"}
    for interactive in ("default", None):
        assert _changes_shown(_review(edit, mode=interactive)).startswith(f"{field}: ")


def test_an_allowed_edit_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger="omnigent.policies.builtins.safety"):
        _review(_NON_ESCALATING, mode="bypassPermissions")
    (record,) = caplog.records
    assert _TASK_ID in record.getMessage()
    assert all(field in record.getMessage() for field in _NON_ESCALATING)


@pytest.mark.parametrize("mode", ["bypassPermissions", "skip"])
@pytest.mark.parametrize("extra", [{}, {"model_override": "model-b"}], ids=["alone", "mixed"])
@pytest.mark.parametrize("field", sorted(_ESCALATING))
def test_an_escalating_edit_still_asks_where_approvals_are_skipped(
    mode: str, extra: dict[str, object], field: str
) -> None:
    task = {**_TASK, "state": "paused"} if field == "state" else _TASK
    result = _review({field: _ESCALATING[field], **extra}, mode=mode, task=task)
    shown = _changes_shown(result)
    label = {"project_name": "project"}.get(field, field)
    assert any(line.startswith(label) for line in shown.splitlines()), shown
    assert "Omnigent Inbox" in str(result["reason"])
    assert ("model_override: model-a → " in shown) == (bool(extra) or field == "agent_id")


def test_an_invalid_edit_is_refused_before_it_can_be_allowed() -> None:
    for invalid in ({"prompt": " "}, {"permission_mode": "null"}):
        result = _review({"model_override": "model-b", **invalid}, mode="bypassPermissions")
        assert result["result"] == "DENY"


def test_an_edit_shows_what_the_server_resets_with_it() -> None:
    """An agent switch clears the settings that belong to the old harness and its session."""
    task = {**_TASK, "session_mode": "continue", "session_id": "conv_1"}
    assert _changes_shown(_review({"agent_id": "ag_2"}, task=task)).splitlines() == [
        "agent_id: ag_1 → ag_2",
        "session_id: conv_1 → none",
        "permission_mode: acceptEdits → agent default; "
        "a continued session keeps its own permission mode",
        "model_override: model-a → agent default",
    ]
    assert _changes_shown(_review({"execution_target": "managed_sandbox"})).splitlines() == [
        "host_id: host_1 → none",
        "workspace: /repo → none",
        "execution_target: connected_host → managed_sandbox",
    ]


def test_a_looser_permission_mode_carries_its_warning() -> None:
    shown = _changes_shown(_review({"permission_mode": "bypassPermissions"}))
    assert shown == (
        "permission_mode: acceptEdits → bypassPermissions "
        "(skips approval prompts, so unattended runs act without asking)"
    )


def test_a_saved_workflows_specifics_show_as_a_diff() -> None:
    task = {**_TASK, "workflow_id": _WORKFLOW_ID, "workflow_details": "Only bugs"}
    assert _review({"workflow_details": " Only bugs\n"}, task=task) == {"result": "ALLOW"}
    shown = _changes_shown(_review({"workflow_details": "Only features"}, task=task))
    assert shown.splitlines()[-2:] == ["-Only bugs", "+Only features"]
    attached = _changes_shown(_review({"workflow_id": _WORKFLOW_ID}))
    assert "the server replaces the current prompt" in attached


def test_a_value_cannot_pass_for_another_line_of_the_card() -> None:
    shown = _changes_shown(_review({"name": "x\nstate: active → paused", "extra\nstate": "y"}))
    assert len(shown.splitlines()) == 2
    assert shown.startswith('name: nightly triage → "x\\nstate')


@pytest.mark.parametrize("task", [None, {**_TASK, "id": "f" * 32}], ids=["missing", "another"])
def test_without_the_stored_task_every_update_asks(task: dict[str, object] | None) -> None:
    result = _review({"model_override": "model-b"}, mode="bypassPermissions", task=task)
    assert result["result"] == "ASK"
    assert "The current task could not be loaded" in str(result["reason"])
    assert "model_override=model-b" in str(result["reason"])
