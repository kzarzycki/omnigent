"""approvals.py write-pending N: only the named PRs are read and written, and the walk of every open PR reads no PR
beyond the open-PR list (#3965)."""

from __future__ import annotations

import contextlib
import json
from typing import Any

import pytest
from approvals_harness import approvals

OPEN = [
    {"number": n, "headRefName": f"b{n}", "headRefOid": f"sha{n}", "baseRefName": "main"}
    for n in (11, 12, 13)
]


@pytest.fixture
def forge(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[Any]]:
    """Three open PRs; what write-pending read and wrote, by kind."""
    seen: dict[str, list[Any]] = {"listed": [], "read": [], "gate": [], "events": [], "base": []}

    def listed() -> list[dict[str, Any]]:
        seen["listed"].append(True)
        return OPEN

    def read(n: int) -> dict[str, Any]:
        seen["read"].append(n)
        return dict(next(p for p in OPEN if p["number"] == n), state="OPEN")

    def policy(base: str) -> contextlib.nullcontext[None]:
        seen["base"].append(base)
        return contextlib.nullcontext()

    monkeypatch.setattr(approvals, "open_pulls", listed)
    monkeypatch.setattr(approvals, "pull_status", read)
    monkeypatch.setattr(approvals, "policy_from", policy)
    monkeypatch.setattr(
        approvals, "pending_gate", lambda n, head: seen["gate"].append((n, head)) or True
    )
    monkeypatch.setattr(approvals, "pending_events", lambda b: seen["events"].append(b) or 0)
    return seen


def test_a_named_pr_is_the_only_one_read_and_written(forge: dict[str, list[Any]]) -> None:
    assert approvals.main(["write-pending", "12"]) == 0
    assert forge == {
        "listed": [],
        "read": [12],
        "gate": [(12, "sha12")],
        "events": ["b12"],
        "base": [None, "main"],  # main's own policy read, then the PR's base
    }


def test_two_named_prs_are_written_in_order(forge: dict[str, list[Any]]) -> None:
    assert approvals.main(["write-pending", "13", "11"]) == 0
    assert forge["read"] == [13, 11] and forge["gate"] == [(13, "sha13"), (11, "sha11")]


def test_no_number_walks_every_open_pr_from_the_list_alone(forge: dict[str, list[Any]]) -> None:
    assert approvals.main(["write-pending"]) == 0
    assert forge["listed"] == [True] and forge["read"] == []
    assert forge["gate"] == [(11, "sha11"), (12, "sha12"), (13, "sha13")]
    assert forge["events"] == ["b11", "b12", "b13"]


@pytest.mark.parametrize("refused", [False, True], ids=["graphql", "rest"])
def test_the_forge_lists_each_open_prs_head_and_reads_a_prs_branch(
    monkeypatch: pytest.MonkeyPatch, refused: bool
) -> None:
    pull = {
        "number": 7,
        "state": "open",
        "base": {"ref": "main"},
        "head": {"ref": "b7", "sha": "s7"},
    }
    listed = {"number": 7, "headRefName": "b7", "headRefOid": "s7", "baseRefName": "main"}
    monkeypatch.setattr(approvals.github, "_rest_only", refused)
    monkeypatch.setattr(
        approvals.github,
        "gh",
        lambda *a, data=None: (
            json.dumps([{**listed, "closingIssuesReferences": []}])
            if "headRefOid" in a[-1].split(",")
            else "[]"
        ),
    )
    monkeypatch.setattr(approvals.github, "rest_pages", lambda _path: [pull])
    monkeypatch.setattr(approvals.github, "rest", lambda _path: pull)
    assert approvals.github.open_pulls(5)[0]["headRefOid"] == "s7"
    assert approvals.github.pull_status(7)["headRefName"] == "b7"
