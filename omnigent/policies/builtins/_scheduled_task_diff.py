"""What a ``sys_scheduled_task_update`` call changes, against the stored task.

The approval policy reads these changes twice: to show a reviewer only what
changes, and to tell an edit that cannot widen what an unattended run may do from
one that can.
"""

from __future__ import annotations

import difflib
import json
import re
from collections.abc import Mapping, Sequence
from typing import NamedTuple

from omnigent.native.permission_modes import APPROVAL_SKIPPING_PERMISSION_MODES

# Fields that leave what a run does, where, when and with which access unchanged.
# Setting ``state`` to "paused" also qualifies; see :func:`is_non_escalating`.
NON_ESCALATING_FIELDS: frozenset[str] = frozenset(
    {"model_override", "reasoning_effort", "name", "archive_when_done"}
)

# The order changes are listed in, multi-line text last.
_FIELD_ORDER = (
    "name",
    "agent_id",
    "rrule",
    "timezone",
    "state",
    "host_id",
    "workspace",
    "base_branch",
    "execution_target",
    "project_name",
    "project_id",
    "session_mode",
    "session_id",
    "permission_mode",
    "max_cost_usd",
    "mcp_services",
    "model_override",
    "reasoning_effort",
    "archive_when_done",
    "finding_mode",
    "workflow_id",
)
_TEXT_FIELDS = ("workflow_details", "prompt")
# The server reads null in these as "keep the stored value".
_NULL_KEEPS = frozenset(
    {
        "name",
        "prompt",
        "rrule",
        "timezone",
        "archive_when_done",
        "finding_mode",
        "mcp_services",
        "session_mode",
        "execution_target",
        "state",
    }
)
# A change to one of these makes a continuing task start a new session.
_SESSION_BOUND_FIELDS = (
    "agent_id",
    "host_id",
    "workspace",
    "base_branch",
    "execution_target",
    "mcp_services",
)
_NULL_LABELS = {
    "model_override": "agent default",
    "reasoning_effort": "agent default",
    "permission_mode": "agent default",
    "max_cost_usd": "no cap",
}
_UNKNOWN_VALUE_CHARS = 60
_MAX_UNKNOWN_FIELDS = 5
_DIFF_CONTEXT_LINES = 2


class FieldChange(NamedTuple):
    """One field an update changes, e.g. ``FieldChange("state", "active", "paused")``."""

    field: str
    old: object
    new: object


class TaskReview(NamedTuple):
    """One task on a proposal card: ``task`` is its stored settings, ``None`` for a create."""

    name: str
    changes: list[FieldChange]
    task: Mapping[str, object] | None


def is_snapshot_of(task: object, scheduled_task_id: object) -> bool:
    """Whether *task* is the stored task the call names, so its values can be compared."""
    return (
        isinstance(task, dict)
        and isinstance(task.get("id"), str)
        and isinstance(scheduled_task_id, str)
        and task["id"].lower() == scheduled_task_id.lower()
    )


def scheduled_task_changes(
    args: Mapping[str, object], task: Mapping[str, object]
) -> list[FieldChange]:
    """The fields the update leaves different, including those the server resets with them.

    An argument the stored task has no field for always counts as a change, so it can
    never pass unreviewed.

    :param args: The tool call's arguments.
    :param task: The stored task, from
        :func:`omnigent.runtime.policies.scheduled_task_snapshot.load_owned_task_snapshot`.
    :returns: The changes in display order; empty when the update changes nothing.
    """
    given = {
        name: value
        for name, value in args.items()
        if name != "scheduled_task_id" and not (value is None and name in _NULL_KEEPS)
    }
    if "workflow_details" in given:
        from omnigent.server.scheduled.workflow_automations import normalize_workflow_details

        # Compared as the server saves them: trimmed, and empty for none.
        details = given["workflow_details"] or ""
        given["workflow_details"] = (
            normalize_workflow_details(details) if isinstance(details, str) else details
        )

    def changes(name: str) -> bool:
        return name in given and (name not in task or given[name] != task[name])

    # What the server resets beside the caller's own changes.
    if changes("agent_id"):
        for name in ("model_override", "reasoning_effort", "permission_mode"):
            given.setdefault(name, None)
    if changes("execution_target"):
        given.setdefault("workspace", None)
        if given["execution_target"] == "managed_sandbox":
            given.setdefault("host_id", None)
            given.setdefault("base_branch", None)
    if given.get("session_mode", task.get("session_mode")) == "new" or any(
        changes(name) for name in _SESSION_BOUND_FIELDS
    ):
        given.setdefault("session_id", None)

    known = [name for name in (*_FIELD_ORDER, *_TEXT_FIELDS) if changes(name)]
    unknown = sorted(name for name in given if name not in (*_FIELD_ORDER, *_TEXT_FIELDS))
    return [FieldChange(name, task.get(name), given[name]) for name in (*known, *unknown)]


def scheduled_task_create_changes(args: Mapping[str, object]) -> list[FieldChange]:
    """Every setting a create supplies, in display order, as a change from nothing.

    ``permission_mode`` is always listed, since it decides what unattended runs may do.
    """
    given = {"permission_mode": None, **args}
    known = [name for name in (*_FIELD_ORDER, *_TEXT_FIELDS) if name in given and name != "name"]
    unknown = sorted(name for name in given if name not in (*_FIELD_ORDER, *_TEXT_FIELDS))
    return [FieldChange(name, None, given[name]) for name in (*known, *unknown)]


def is_non_escalating(changes: list[FieldChange]) -> bool:
    """Whether every change is one an unattended run gains nothing from."""
    return all(
        change.field in NON_ESCALATING_FIELDS
        or (change.field == "state" and change.new == "paused")
        for change in changes
    )


def _value(field: str, value: object) -> str:
    """One line for *value*, quoted when it could pass for something else on the card."""
    if value is None:
        return _NULL_LABELS.get(field, "none")
    if isinstance(value, str):
        ambiguous = (
            not value
            or not value.isprintable()
            or value != " ".join(value.split())
            or "→" in value
            or value in (_NULL_LABELS.get(field), "none")
        )
        return json.dumps(value) if ambiguous else value
    return json.dumps(value, default=str)


def _diff_lines(old: object, new: object) -> list[str]:
    """The unified diff of two texts, without its file header."""
    before = old if isinstance(old, str) else ""
    after = new if isinstance(new, str) else json.dumps(new, default=str)
    return list(
        difflib.unified_diff(
            before.splitlines(), after.splitlines(), lineterm="", n=_DIFF_CONTEXT_LINES
        )
    )[2:]


def _text_diff(field: str, old: object, new: object) -> str:
    """A unified diff of two texts.

    Unchanged lines start with "|" rather than a space: the card collapses leading
    spaces, so an unchanged "- item" would otherwise read as a removed line.
    """
    lines = _diff_lines(old, new)
    if not lines:
        return f"{field}: only line endings change"
    body = "\n".join(f"| {line[1:]}" if line.startswith(" ") else line for line in lines)
    return f"{field} (unified diff):\n{body}"


def _note(change: FieldChange, changes: list[FieldChange], task: Mapping[str, object]) -> str:
    """What a reviewer must know about a change beyond its two values, or ``""``."""
    note = ""
    if change.field == "permission_mode":
        if change.new in APPROVAL_SKIPPING_PERMISSION_MODES:
            note += " (skips approval prompts, so unattended runs act without asking)"
        if _after("session_mode", changes, task) == "continue":
            note += "; a continued session keeps its own permission mode"
    elif change.field == "workflow_id" and change.new is not None and change.old is None:
        note += " (the server replaces the current prompt with one that runs it)"
    return note


def render_changes(changes: list[FieldChange], task: Mapping[str, object]) -> str:
    """The changes as ``field: old → new`` lines, then a diff per changed text."""
    lines: list[str] = []
    texts: list[str] = []
    unknown: list[str] = []
    for change in changes:
        field, old, new = change
        if field in _TEXT_FIELDS:
            texts.append(_text_diff(field, old, new))
        elif field == "project_name":
            # The project it names is looked up, or created, only once the call runs.
            current = _value("project_id", task.get("project_id"))
            lines.append(f"project: {current} → the project named {json.dumps(new, default=str)}")
        elif field not in _FIELD_ORDER:
            pair = f"{_value('', field)}: {_value(field, new)}"
            if len(pair) > _UNKNOWN_VALUE_CHARS:
                pair = pair[: _UNKNOWN_VALUE_CHARS - 3] + "..."
            unknown.append(f"{pair} (not a known setting)")
        else:
            pair = f"{field}: {_value(field, old)} → {_value(field, new)}"
            lines.append(pair + _note(change, changes, task))
    if len(unknown) > _MAX_UNKNOWN_FIELDS:
        hidden = len(unknown) - _MAX_UNKNOWN_FIELDS
        unknown = [*unknown[:_MAX_UNKNOWN_FIELDS], f"... and {hidden} more unknown settings"]
    return "\n".join([*lines, *unknown, *texts])


def _after(field: str, changes: list[FieldChange], task: Mapping[str, object]) -> object:
    """*field*'s value once the update is saved."""
    return next((change.new for change in changes if change.field == field), task.get(field))


def _longest_backtick_run(text: str) -> int:
    return max((len(run) for run in re.findall("`+", text)), default=0)


def _code_cell(text: str) -> str:
    """*text* as a Markdown code span in a table cell, so no value can add markup or cells."""
    ticks = "`" * (_longest_backtick_run(text) + 1)
    return f"{ticks} {text} {ticks}".replace("|", "\\|")


def _fenced(lines: Sequence[str]) -> str:
    """*lines* as a Markdown diff block that no line in it can close."""
    fence = "`" * max(3, *(_longest_backtick_run(line) + 1 for line in lines))
    return "\n".join([f"{fence}diff", *lines, fence])


def render_proposal(reviews: Sequence[TaskReview]) -> str:
    """One Markdown card for a proposal: a table of changed settings, then text diffs.

    :param reviews: The tasks that change, each with at least one change.
    :returns: Markdown in which every value the agent supplied is inside a code span or block.
    """
    count = len(reviews)
    rows = ["| Task | Setting | Before | After |", "| --- | --- | --- | --- |"]
    blocks: list[str] = []
    for name, changes, task in reviews:
        label = _code_cell(_value("", name))
        title = label if task is not None else f"{label} (new)"
        settings: Mapping[str, object] = task or {}
        for change in changes:
            field, old, new = change
            # The project a name refers to is looked up, or created, on approval.
            if field == "project_name":
                old = settings.get("project_id")
            before = _code_cell(_value(field, old)) if task is not None else "-"
            if field in _TEXT_FIELDS:
                lines = _diff_lines(old, new)
                before = "-" if task is None else "see below"
                rows.append(f"| {title} | {field} | {before} | see below |")
                blocks.append(
                    f"{title} {field}:\n\n{_fenced(lines)}"
                    if lines
                    else f"{title} {field}: only line endings change, or it stays empty"
                )
                continue
            setting = field if field in _FIELD_ORDER else f"{_code_cell(field)} (unknown)"
            after = _code_cell(_value(field, new)) + _note(change, changes, settings)
            rows.append(f"| {title} | {setting} | {before} | {after} |")
    heading = (
        f"Apply {'this change' if count == 1 else f'these changes to {count} scheduled tasks'}?"
    )
    return "\n\n".join([heading, "\n".join(rows), *blocks])
