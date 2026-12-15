"""The default branch is what origin says its HEAD is now; the clone's recorded origin/HEAD, which `git fetch` never
moves, is read only when origin can't be reached (#3197). Every gatekeeper reader takes it from one lookup."""

from __future__ import annotations

import subprocess
from typing import Any

import pytest
from approvals_harness import approvals
from test_approvals import put_policy

events = approvals.loop_events


def test_origin_names_the_default_branch_over_the_clones_stale_record(stale_head: Any) -> None:
    assert events.default_branch(stale_head.repo) == "trunk"


def test_the_recorded_origin_head_answers_only_when_origin_cant_be_reached(stale_head: Any) -> None:
    stale_head.cut()
    assert events.default_branch(stale_head.repo) == "main"
    events.DEFAULT_BRANCHES.clear()
    stale_head.git(stale_head.repo, "update-ref", "--no-deref", "-d", "refs/remotes/origin/HEAD")
    assert events.default_branch(stale_head.repo) is None


def test_the_policy_is_read_from_the_branch_origin_names(
    stale_head: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`check setup` and every other policy read: the base's .gatekeeper.yml, origin/trunk's, not the stale main's."""
    monkeypatch.chdir(stale_head.repo)
    monkeypatch.setattr(approvals, "one_repo", lambda: None)
    tip = stale_head.git(stale_head.repo, "rev-parse", "origin/trunk").strip()
    assert approvals.policy_base(str(stale_head.repo)) == ("origin/trunk", tip)
    assert approvals.gate()[0] == "echo trunk"


def test_a_clone_with_no_working_tree_fetches_the_policy_from_the_branch_origin_names(
    stale_head: Any,
) -> None:
    stale_head.git(stale_head.repo, "update-ref", "-d", "refs/remotes/origin/trunk")
    (stale_head.repo / ".git" / "index").unlink()
    assert approvals.policy_ref(stale_head.repo) == "refs/remotes/origin/trunk"
    assert stale_head.git(stale_head.repo, "rev-parse", "refs/remotes/origin/trunk").strip()


def test_local_ci_diffs_against_the_branch_origin_names(
    stale_head: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(stale_head.repo)
    assert approvals.base_branch(None) == "trunk"
    events.DEFAULT_BRANCHES.clear()
    stale_head.cut()
    assert approvals.base_branch(None) == "main"


def test_check_build_reads_the_files_changed_since_the_branch_origin_names(
    stale_head: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Before a PR, the branch's files are those since it left origin's default: trunk's own commit is no change."""
    repo = stale_head.repo
    stale_head.git(repo, "switch", "-qc", "work", "origin/trunk")
    (repo / "app.py").write_text("x = 1\n")
    stale_head.git(repo, "add", "-A")
    stale_head.git(repo, "commit", "-qm", "work")
    monkeypatch.chdir(repo)
    assert approvals.unopened()["files"]["nodes"] == [{"path": "app.py"}]


def test_the_forge_remote_setting_is_read_from_the_branch_origin_names(
    stale_head: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, seed = stale_head.repo, stale_head.origin.parent / "seed"
    put_policy(seed, "checks:\n  gate: echo trunk\nloop:\n  forge_remote: fork\n")
    stale_head.git(seed, "add", ".gatekeeper.yml")
    stale_head.git(seed, "commit", "-qm", "names the fork")
    stale_head.git(seed, "push", "-q", str(stale_head.origin), "trunk")
    stale_head.git(repo, "fetch", "-q", "origin")
    stale_head.git(repo, "remote", "add", "fork", str(stale_head.origin))
    stale_head.git(repo, "branch", "--unset-upstream")
    monkeypatch.chdir(repo)
    assert approvals.forge() == "fork"


def test_one_run_asks_origin_once(stale_head: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(stale_head.repo)
    monkeypatch.setattr(approvals, "one_repo", lambda: None)
    asked: list[list[str]] = []
    real = subprocess.run

    def run(args: list[str], *rest: Any, **kw: Any) -> Any:
        if "ls-remote" in args and "--symref" in args:
            asked.append(args)
        return real(args, *rest, **kw)

    monkeypatch.setattr(subprocess, "run", run)
    for _ in range(3):
        assert approvals.gate()[0] == "echo trunk"
        assert approvals.base_branch(None) == "trunk"
    assert len(asked) == 1
