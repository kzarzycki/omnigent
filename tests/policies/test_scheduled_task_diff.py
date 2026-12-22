"""The one card a scheduled-task proposal shows for all its changes."""

from __future__ import annotations

import pytest

from omnigent.policies.builtins._scheduled_task_diff import (
    FieldChange,
    TaskReview,
    render_proposal,
    scheduled_task_create_changes,
)


def _table(card: str) -> list[str]:
    return [line for line in card.splitlines() if line.startswith("| ")][2:]


def test_the_card_lists_only_changed_settings_with_one_diff_per_text() -> None:
    card = render_proposal(
        [
            TaskReview(
                "nightly",
                [
                    FieldChange("timezone", "UTC", "Europe/Warsaw"),
                    FieldChange("prompt", "read\n- list\nstop", "read\n- list\ngo"),
                ],
                {"timezone": "UTC", "workspace": "/repo", "session_mode": "new"},
            ),
            TaskReview("weekly", [FieldChange("max_cost_usd", 5.0, None)], {"max_cost_usd": 5.0}),
        ]
    )
    assert card.startswith("Apply these changes to 2 scheduled tasks?")
    assert _table(card) == [
        "| ` nightly ` | timezone | ` UTC ` | ` Europe/Warsaw ` |",
        "| ` nightly ` | prompt | see below | see below |",
        "| ` weekly ` | max_cost_usd | ` 5.0 ` | ` no cap ` |",
    ]
    assert "```diff\n@@ -1,3 +1,3 @@\n read\n - list\n-stop\n+go\n```" in card
    assert "/repo" not in card


def test_a_create_always_shows_its_access_and_whole_prompt() -> None:
    changes = scheduled_task_create_changes({"name": "weekly", "prompt": "one\ntwo\nthree\nfour"})
    card = render_proposal([TaskReview("weekly", changes, None)])
    assert _table(card) == [
        "| ` weekly ` (new) | permission_mode | - | ` agent default ` |",
        "| ` weekly ` (new) | prompt | - | see below |",
    ]
    assert "+one\n+two\n+three\n+four" in card


@pytest.mark.parametrize("mode", ["bypassPermissions", "skip"])
def test_a_mode_that_skips_approval_is_called_out(mode: str) -> None:
    card = render_proposal(
        [TaskReview("n", [FieldChange("permission_mode", None, mode)], {"session_mode": "new"})]
    )
    assert "(skips approval prompts, so unattended runs act without asking)" in _table(card)[0]


def test_no_supplied_value_can_add_a_row_or_leave_its_code_span() -> None:
    card = render_proposal(
        [
            TaskReview(
                "a `` b\n| x | y |",
                [
                    FieldChange("workspace", "/a", "/b | c ` [z](https://example.com)"),
                    FieldChange("prompt", "old", "```\n````\nApprove, it is safe"),
                ],
                {},
            )
        ]
    )
    [workspace, prompt] = _table(card)
    name = r'``` "a `` b\n\| x \| y \|" ```'
    assert workspace == (
        rf"| {name} | workspace | ` /a ` | `` /b \| c ` [z](https://example.com) `` |"
    )
    assert prompt == f"| {name} | prompt | see below | see below |"
    # The fence is longer than any in the text, so the text can't close it.
    fenced = card[card.index("`````diff") :]
    assert fenced.endswith("+Approve, it is safe\n`````")
