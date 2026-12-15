"""approvals.py queue-select (R6, #2279): a consumer's merge-queue job runs the verb on the batch it checked out and
runs each line it prints. Driven as that job drives it, a subprocess in a clone of a bare origin, with no forge."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from test_approvals import loop_md

APPROVALS = (
    Path(__file__).resolve().parents[1] / "skills" / "gatekeeper" / "scripts" / "approvals.py"
)


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


# a stand-in `mise` for a project whose selection is a command, not a pytest map: it logs what it ran and the base
MISE = """#!/bin/sh
echo "mise $* base=${GATE_BASE:-unset}" >> "$(dirname "$0")/ran.log"
"""

AFFECTED = "checks:\n  affected: mise run test:affected\n"


@pytest.fixture
def batch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A project on main whose .gatekeeper.yml is set by `loop(text, policy)`, and `batch(*prs)`: each PR (its number and the file it
    adds) branches off main and merges onto a batch branch the way a queue builds one (`Merge of PR <n>`), leaving
    HEAD on the batch; with `squash=True`, as a squash queue does (`pr <n> (#<n>)`, its head on origin's
    `refs/pull/<n>/head` as GitHub keeps it), after the PRs in `recorded` record and `main_change` (a file and its
    text) lands on main, when given. `run(*args)` runs approvals.py there; `record(pr)` records the PR's affected tests on its head."""
    origin, repo = tmp_path / "origin.git", tmp_path / "repo"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    subprocess.run(["git", "clone", "-q", str(origin), str(repo)], check=True, capture_output=True)
    git(repo, "config", "user.email", "loop@example.com")
    git(repo, "config", "user.name", "loop")
    git(repo, "checkout", "-q", "-b", "main")
    for var in ("GATE_BASE", "FULL_GATE", "GATE_SLOTS"):
        monkeypatch.delenv(var, raising=False)
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "mise").write_text(MISE)
    (tools / "mise").chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}",
        "GATEKEEPER_POLICY_FROM_WORKING_TREE": "1",
        "GATE_SLOTS": "off",
    }
    ran = tools / "ran.log"

    def commit(path: str, text: str, message: str) -> None:
        (repo / path).write_text(text)
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", message)

    def loop(text: str, policy: str = 'loop:\n  gate: "true"\n') -> str:
        commit(".gatekeeper.yml", loop_md(text + policy), "loop")
        git(repo, "push", "-q", "-u", "origin", "main")
        return git(repo, "rev-parse", "HEAD")

    def run(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(APPROVALS), *args],
            cwd=repo,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    def build(
        *prs: int,
        squash: bool = False,
        main_change: tuple[str, str] | None = None,
        recorded: tuple[int, ...] = (),
    ) -> None:
        for pr in prs:
            git(repo, "checkout", "-q", "-b", f"pr{pr}", "main")
            commit(f"f{pr}.py", f"x = {pr}\n", f"pr {pr}")
            git(repo, "push", "-q", "origin", f"pr{pr}", f"pr{pr}:refs/pull/{pr}/head")
        for pr in recorded:  # before main moves, as a PR records against the base it branched from
            record(pr)
        if main_change:
            git(repo, "checkout", "-q", "main")
            commit(*main_change, "main moves")
            git(repo, "push", "-q", "origin", "main")
        git(repo, "checkout", "-q", "-b", "batch", "main")
        for pr in prs:
            if not squash:
                git(repo, "merge", "-q", "--no-ff", "-m", f"Merge of PR {pr}", f"pr{pr}")
                continue
            merged = subprocess.run(
                ["git", "merge", "-q", "--squash", f"pr{pr}"],
                cwd=repo,
                capture_output=True,
                check=False,
            )
            if merged.returncode:  # a conflict: the queue's hand resolves it to the PR's side
                git(repo, "checkout", "--theirs", ".")
                git(repo, "add", "-A")
            git(repo, "commit", "-qm", f"pr {pr} (#{pr})")

    def record(pr: int) -> None:
        here = git(repo, "rev-parse", "--abbrev-ref", "HEAD")
        git(repo, "checkout", "-q", f"pr{pr}")
        done = run("affected-tests", "--record", "--base", "origin/main")
        git(repo, "checkout", "-q", here)
        assert done.returncode == 0, done.stdout + done.stderr

    def job(stdout: str) -> list[int]:
        """What the consumer's job does with the verb's output: each line through `sh -c`, every one to pass."""
        return [
            subprocess.run(["sh", "-c", line], cwd=repo, env=env, check=False).returncode
            for line in stdout.splitlines()
        ]

    return {
        "job": job,
        "repo": repo,
        "loop": loop,
        "build": build,
        "run": run,
        "record": record,
        "ran": lambda: ran.read_text().splitlines() if ran.exists() else [],
    }


def test_a_batch_whose_prs_all_have_a_record_runs_only_the_unkeyed_checks(batch) -> None:
    batch["loop"](
        AFFECTED,
        "loop:\n  gate: echo live\nselect:\n  unkeyed: [echo live]\n",
    )
    batch["build"](1, 2)
    batch["record"](1)
    batch["record"](2)
    done = batch["run"]("queue-select", "main")
    assert done.returncode == 0, done.stdout + done.stderr
    assert done.stdout.splitlines() == ["echo live"], done.stderr
    assert done.stderr.count("record found") == 2, done.stderr
    assert batch["job"](done.stdout) == [0]


def test_a_pr_with_no_record_runs_its_own_affected_tests_from_its_branch_point(batch) -> None:
    point = batch["loop"](AFFECTED)
    batch["build"](1, 2)
    batch["record"](1)
    done = batch["run"]("queue-select", "main")
    assert done.returncode == 0, done.stdout + done.stderr
    lines = done.stdout.splitlines()
    assert len(lines) == 1 and lines[0].endswith(f"affected-tests --base {point}"), done.stdout
    assert "PR #2: no record, so its own affected tests run" in done.stderr
    before = len(batch["ran"]())
    assert batch["job"](done.stdout) == [0]
    assert batch["ran"]()[before:] == [f"mise run test:affected base={point}"]


def test_a_project_with_no_affected_tests_line_still_gets_a_floor_for_a_pr_with_no_record(
    batch,
) -> None:
    point = batch["loop"]("")
    batch["build"](1)
    done = batch["run"]("queue-select", "main")
    assert done.returncode == 0, done.stdout + done.stderr
    lines = done.stdout.splitlines()
    assert len(lines) == 1 and lines[0].endswith(f"affected-tests --base {point}"), done.stdout
    assert "PR #1: no record, so its own affected tests run" in done.stderr


def test_a_squash_queue_reads_each_prs_record_by_the_number_in_its_subject(batch) -> None:
    """A squash queue's commit has one parent: its PR is the `(#<n>)` in its subject, whose head on the forge merged onto
    that parent gives the commit's tree, so a recorded PR runs nothing and the other runs its floor (#4060)."""
    point = batch["loop"](AFFECTED)
    batch["build"](1, 2, squash=True)
    batch["record"](1)
    done = batch["run"]("queue-select", "main")
    assert done.returncode == 0, done.stdout + done.stderr
    assert "PR #1 (head" in done.stderr and done.stderr.count("record found") == 1, done.stderr
    assert "PR #2: no record, so its own affected tests run" in done.stderr
    lines = done.stdout.splitlines()
    assert len(lines) == 1 and lines[0].endswith(f"affected-tests --base {point}"), done.stdout


def test_a_squash_queue_on_a_moved_base_still_reads_a_record_the_squash_matches(batch) -> None:
    """The base moving under the PR is the queue's cross-change concern, as with a merge queue: the squash still holds
    exactly the PR's change, so its record counts."""
    batch["loop"](AFFECTED)
    batch["build"](1, 2, squash=True, main_change=("other.py", "y = 1\n"), recorded=(1, 2))
    done = batch["run"]("queue-select", "main")
    assert done.returncode == 0 and done.stderr.count("record found") == 2, done.stderr
    assert "nothing to run: every PR has a record" in done.stderr and done.stdout == ""


def test_a_prs_own_head_is_never_read_as_its_squash(batch) -> None:
    """A commit that IS the head `refs/pull/<n>/head` names (a PR head checked out, not a squash of it) reads no record."""
    batch["loop"](AFFECTED)
    batch["build"](1, recorded=(1,))
    repo = batch["repo"]
    git(repo, "commit", "-q", "--amend", "-m", "pr 1 (#1)")
    git(repo, "push", "-q", "-f", "origin", "pr1:refs/pull/1/head")
    git(repo, "checkout", "-q", "pr1")
    git(repo, "commit", "-q", "--amend", "--no-edit", "-m", "pr 1 (#1)")
    git(repo, "push", "-q", "-f", "origin", "pr1:refs/pull/1/head")
    done = batch["run"]("queue-select", "main")
    assert done.returncode == 0, done.stdout + done.stderr
    assert "record found" not in done.stderr and "is PR #1's own head" in done.stderr, done.stderr


@pytest.mark.parametrize("how", ["head-moved", "conflict", "other-content", "rebase"])
def test_a_squash_queue_entry_its_prs_head_does_not_make_reads_no_record(batch, how: str) -> None:
    """A record is read only for the change the queue landed: a head pushed since, a squash over a conflict, a squash
    holding more than the PR, or a rebase queue's commits (no `(#<n>)`) fall back to the batch's affected tests."""
    batch["loop"](AFFECTED)
    repo = batch["repo"]
    conflict = ("f1.py", "x = 'main'\n") if how == "conflict" else None
    batch["build"](1, squash=how != "rebase", main_change=conflict, recorded=(1,))
    if how == "rebase":
        git(repo, "reset", "-q", "--hard", "main")
        git(repo, "cherry-pick", "pr1")
    if how == "head-moved":
        git(repo, "checkout", "-q", "pr1")
        (repo / "f1.py").write_text("x = 11\n")
        git(repo, "commit", "-qam", "pr 1 again")
        git(repo, "push", "-q", "origin", "pr1:refs/pull/1/head")
        git(repo, "checkout", "-q", "batch")
    if how == "other-content":
        (repo / "extra.py").write_text("z = 1\n")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "--amend", "--no-edit")
    done = batch["run"]("queue-select", "main")
    assert done.returncode == 0, done.stdout + done.stderr
    assert (
        "record found" not in done.stderr and "the commits don't split into PRs" in done.stderr
    ), done.stderr
    said = {
        "head-moved": "is not PR #1's head",
        "conflict": "can't be merged onto",
        "other-content": "is not PR #1's head",
        "rebase": "a rebase queue's commits never split into PRs",
    }[how]
    assert said in done.stderr, done.stderr
    assert done.stdout.strip().endswith("affected-tests --base main"), done.stdout
