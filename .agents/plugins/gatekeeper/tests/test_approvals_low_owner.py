"""approvals.py: a level whose `merge` asks an approval (`owner`) holds a satisfied-verdict PR with no go, in `check merge`
and in `land`, written in block or flow style, in gatekeeper.md or loop.md (#3211). Whoever gives the go counts; none, no
merge."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from approvals_harness import (
    HEAD,
    approvals,
    gatekeeper_md,
    gating,  # noqa: F401
    judged_pr,
    judging,
    lands,  # noqa: F401
    loop_md,
    note,
    record,
    status,
)

FLOW = "levels: {low: {merge: approval}, high: {merge: approval}}\n"
BLOCK = "levels:\n  low:\n    merge: approval\n  high:\n    merge: approval\n"
STYLES = pytest.mark.parametrize("settings", [FLOW, BLOCK], ids=["flow", "block"])
WAITS = "waits for an approver's go on its head"


@STYLES
def test_check_merge_refuses_a_satisfied_pr_with_no_go_under_a_low_level_asking_approval(
    gating: Any, capsys: pytest.CaptureFixture[str], settings: str
) -> None:
    state, _ = gating
    Path("docs/agents/loop.md").write_text(loop_md(settings))
    state["pull"] = judged_pr(judging("low — fine"))
    assert approvals.main(["check", "merge", "7"]) == approvals.WAITING
    out = capsys.readouterr().out
    assert WAITS in out and "`levels.low.merge` is `approval`" in out


@STYLES
def test_the_policy_in_gatekeeper_md_gates_alike(
    gating: Any, capsys: pytest.CaptureFixture[str], settings: str
) -> None:
    state, _ = gating
    Path("docs/agents/loop.md").write_text("# Loop\n\nprose only\n")
    Path("docs/agents/gatekeeper.md").write_text(gatekeeper_md(settings))
    state["pull"] = judged_pr(judging("low — fine"))
    assert approvals.main(["check", "merge", "7"]) == approvals.WAITING
    assert WAITS in capsys.readouterr().out


@STYLES
def test_land_merges_nothing_without_the_go_and_merges_with_one_by_anyone(
    lands: dict[str, Any], hub: dict[str, list[dict[str, Any]]], settings: str
) -> None:
    (lands["work"] / "docs" / "agents" / "loop.md").write_text(loop_md(settings))
    head = lands["open"](1, {"1.txt": "1\n"})
    code, lines = lands["land"]("1")
    assert code == approvals.WAITING and any(WAITS in line for line in lines), lines
    assert lands["merged"]() == []
    # a go on the head by a person other than the one who opened it: any account that may write counts
    lands["pulls"][1]["comments"]["nodes"].append(note(record("merge", "owner", head=head)))
    hub[head] = [status("owner", f"The approver's go on {head[:12]}")]
    code, lines = lands["land"]("1")
    assert code == 0, lines
    assert lands["merged"]() == ["1"]


def test_a_label_is_no_go_for_a_level_asking_approval_whoever_adds_it(
    gating: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """Into the default branch `approved:merge` is no go (a label can't be pinned to a head), added by a person or a
    bot alike; only the head-pinned go is."""
    state, _ = gating
    Path("docs/agents/loop.md").write_text(loop_md(FLOW))
    for actor in ({"__typename": "User", "login": "octocat"}, {"__typename": "Bot", "login": "ci"}):
        state["pull"] = judged_pr(judging("low — fine"), labels=("approved:merge",))
        state["pull"]["timelineItems"]["nodes"] = [
            {
                "createdAt": "2026-10-01T11:00:00Z",
                "actor": actor,
                "label": {"name": "approved:merge"},
            }
        ]
        assert approvals.main(["check", "merge", "7"]) == approvals.WAITING
        assert WAITS in capsys.readouterr().out
    assert HEAD
