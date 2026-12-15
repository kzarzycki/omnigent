"""gatekeeper.py: opt-in forge auto-land policy, CLI verb, and workflow template (#4200)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml
from approvals_harness import approvals, git_in, lands, put_policy  # noqa: F401
from test_approvals_batch_wait import policy

SKILL_DIR = Path(__file__).resolve().parents[1] / "skills/gatekeeper"


def _set_policy(lands: dict[str, Any], text: str) -> None:
    work = lands["work"]
    put_policy(work, text)
    git_in(work, "add", ".gatekeeper.yml")
    git_in(work, "commit", "-q", "-m", "policy")
    git_in(work, "push", "-q", "origin", "HEAD:refs/heads/main")
    git_in(work, "fetch", "-q", "origin")


def _record_merges(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, str, str]]:
    merged: list[tuple[int, str, str]] = []
    forge = approvals.port("forge")
    monkeypatch.setattr(
        forge, "merge", lambda number, method, head: merged.append((number, method, head))
    )
    return merged


def test_auto_land_disabled_by_default(
    lands: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """When `land.auto_land` is unset or false, `auto-land` skips cleanly without merging."""
    lands["open"](7, {"7.txt": "7\n"})
    merged = _record_merges(monkeypatch)

    code = approvals.main(["auto-land", "7"])
    out = capsys.readouterr().out
    assert code == 0
    assert "land.auto_land is disabled" in out
    assert merged == []

    policy(lands, "land:\n  auto_land: false")
    code = approvals.main(["auto-land", "7"])
    out = capsys.readouterr().out
    assert code == 0
    assert "land.auto_land is disabled" in out
    assert merged == []


def test_auto_land_reads_policy_from_origin_base_not_working_tree(
    lands: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A working-tree `.gatekeeper.yml` with `auto_land: true` cannot override `origin/main` having it off."""
    _set_policy(lands, "land:\n  auto_land: false\n")
    lands["open"](7, {"7.txt": "7\n"})
    # Working tree enables auto_land, while origin/main keeps it disabled
    put_policy(lands["work"], "land:\n  auto_land: true\n")
    monkeypatch.delenv("GATEKEEPER_POLICY_FROM_WORKING_TREE", raising=False)
    merged = _record_merges(monkeypatch)

    code = approvals.main(["auto-land", "7"])
    out = capsys.readouterr().out
    assert code == 0
    assert "land.auto_land is disabled" in out
    assert merged == []


def test_auto_land_merges_gates_pr_pinned_to_head(
    lands: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """With `land.auto_land: true` and `check merge` passing with `merge: gates`, squash-merges pinned to head."""
    policy(lands, "land:\n  auto_land: true")
    head = lands["open"](7, {"7.txt": "7\n"})
    merged = _record_merges(monkeypatch)

    code = approvals.main(["auto-land", "7", "--dry-run"])
    out = capsys.readouterr().out
    assert code == 0
    assert f"PR #7: dry-run: would squash-merge at {head} (merge: gates)" in out
    assert merged == []

    code = approvals.main(["auto-land", "7"])
    out = capsys.readouterr().out
    assert code == 0
    assert f"PR #7: auto-landed (squash) at {head}" in out
    assert merged == [(7, "squash", head)]


def test_auto_land_skips_non_gates_draft_and_unready_prs(
    lands: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """High-risk/critical (`merge: approval`/`go`), drafts, closed, unverified, unrecorded, non-squash, signed, and queue repos never auto-merge."""
    _set_policy(
        lands,
        "land:\n  auto_land: true\nrisk:\n  critical_paths:\n    - critical/**\n  paths:\n    - risky/**\n",
    )
    merged = _record_merges(monkeypatch)

    # 1. Draft PR
    lands["open"](7, {"7.txt": "7\n"})
    lands["pulls"][7]["isDraft"] = True
    assert approvals.main(["auto-land", "7"]) == 0
    assert "draft; skipping auto-land" in capsys.readouterr().out
    assert merged == []

    # 2. Closed PR
    lands["open"](8, {"8.txt": "8\n"})
    lands["pulls"][8]["state"] = "CLOSED"
    assert approvals.main(["auto-land", "8"]) == 0
    assert "state is CLOSED, not OPEN; skipping auto-land" in capsys.readouterr().out
    assert merged == []

    # 3. Critical-path PR (`merge: approval`): never auto-merged even if check merge passes
    lands["open"](9, {"critical/auth.py": "x = 1\n"})
    lands["pulls"][9]["files"] = {"nodes": [{"path": "critical/auth.py"}]}
    monkeypatch.setattr(approvals, "checked", lambda _point, _pull: 0)
    assert approvals.main(["auto-land", "9"]) == 0
    out = capsys.readouterr().out
    assert "merge policy is approval (not gates)" in out
    assert merged == []

    # 4. High-risk PR (`merge: go`): never auto-merged even if check merge passes
    lands["open"](10, {"risky/pay.py": "x = 1\n"})
    lands["pulls"][10]["files"] = {"nodes": [{"path": "risky/pay.py"}]}
    assert approvals.main(["auto-land", "10"]) == 0
    out = capsys.readouterr().out
    assert "merge policy is go (not gates)" in out
    assert merged == []

    # 5. Unready / failing check merge (exit 3 / waiting)
    lands["open"](11, {"11.txt": "11\n"})
    monkeypatch.setattr(approvals, "checked", lambda _point, _pull: approvals.WAITING)
    assert approvals.main(["auto-land", "11"]) == 0
    assert "check merge exited 3; skipping auto-land" in capsys.readouterr().out
    assert merged == []

    # 6. Head without recorded gate pass is never auto-merged
    monkeypatch.setattr(approvals, "checked", lambda _point, _pull: 0)
    monkeypatch.setattr(approvals, "head_recorded", lambda _pull: False)
    assert approvals.main(["auto-land", "11"]) == 0
    assert "head has no recorded gate pass; skipping auto-land" in capsys.readouterr().out
    assert merged == []
    monkeypatch.setattr(approvals, "head_recorded", lambda _pull: True)

    # 7. merge_commit_heads PR is skipped (never squashed)
    _set_policy(lands, "land:\n  auto_land: true\n  merge_commit_heads:\n    - '*'\n")
    assert approvals.main(["auto-land", "11"]) == 0
    assert "merge method is merge (not squash); skipping auto-land" in capsys.readouterr().out
    assert merged == []

    # 8. signed_squash_to repo is skipped
    _set_policy(
        lands,
        "land:\n  auto_land: true\n  signed_squash_to: main\n  allowed_signers: .git/allowed_signers\n",
    )
    assert approvals.main(["auto-land", "11"]) == 0
    assert "land.signed_squash_to is set; skipping forge auto-land" in capsys.readouterr().out
    assert merged == []

    # 9. Repo with land.queue configured skips direct auto-land
    policy(lands, "land:\n  auto_land: true\n  queue: mergify")
    assert approvals.main(["auto-land", "11"]) == 0
    assert "base uses merge queue (mergify); skipping direct auto-land" in capsys.readouterr().out
    assert merged == []

    # 10. Base ruleset with merge_queue rule (even without land.queue) skips direct auto-land
    policy(lands, "land:\n  auto_land: true")

    class QueueRules(set):  # type: ignore[type-arg]
        queue = "SQUASH"

    monkeypatch.setattr(approvals, "required_checks", lambda _base: QueueRules())
    assert approvals.main(["auto-land", "11"]) == 0
    assert "base uses merge queue (github); skipping direct auto-land" in capsys.readouterr().out
    assert merged == []


def test_auto_land_workflow_template_is_valid_and_referenced() -> None:
    """The shipped `auto-land.yml` template is valid YAML, runs from default branch, installs uv, and is in SKILL.md."""
    workflow_path = SKILL_DIR / "auto-land.yml"
    assert workflow_path.is_file()
    text = workflow_path.read_text()
    data = yaml.safe_load(text)
    assert data["name"] == "Auto-land"
    # PyYAML 1.1 parses bare `on:` as boolean True
    triggers = data.get("on", data.get(True))
    assert "pull_request" not in triggers
    assert "pull_request_review" not in triggers
    assert "pull_request_target" in triggers
    assert "check_suite" in triggers
    assert "status" in triggers
    assert data["permissions"]["contents"] == "write"
    assert data["permissions"]["pull-requests"] == "write"
    assert data["permissions"]["issues"] == "write"
    steps = data["jobs"]["auto-land"]["steps"]
    checkout = next(s for s in steps if str(s.get("uses", "")).startswith("actions/checkout@"))
    assert checkout["with"]["ref"] == "${{ github.event.repository.default_branch }}"
    assert any("astral-sh/setup-uv@" in str(s.get("uses", "")) for s in steps)
    assert "gatekeeper.py auto-land" in text
    assert "auto-land.yml" in (SKILL_DIR / "SKILL.md").read_text()
