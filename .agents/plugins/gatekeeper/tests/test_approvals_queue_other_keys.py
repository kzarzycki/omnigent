"""#4334: the queue's other-key diagnostic and the explicit-base callers, on local bare origins."""

from __future__ import annotations

import shlex
from pathlib import Path

import pytest
from approvals_harness import approvals, git_in
from test_approvals_gate_steps_narrowing import project  # noqa: F401  (a fixture)
from test_approvals_rerun_tests import red_head, worker  # noqa: F401  (a fixture)


def expected_record(head, point):
    words = approvals.tests_record_words(point, head)
    assert words is not None
    return shlex.join(words[:-1]) + approvals.NARROWED


def test_a_record_of_another_command_is_named_without_claiming_another_base(project):
    project["start"]()
    head = project["pr"](1)
    point = project["point"]()
    assert approvals.main(["local-ci", "--record"]) == 0
    tree = approvals.tree_of(head)
    command = expected_record(head, point)
    expected = approvals.record_name(tree, command)
    other = approvals.RECORD_REF.format(approvals.record_name(tree, f"{project['command']} unit"))
    found, reason = approvals.queue_recorded(head, point)
    assert not found and expected in reason and other in reason, reason
    assert "selected against another base" not in reason, (
        reason
    )  # the gate may have run another command


@pytest.mark.parametrize("ref_format", [approvals.RECORD_REF, approvals.RECORD_BRANCH])
def test_rejected_record_is_not_a_different_key(project, ref_format, capsys):
    project["start"]()
    head = project["pr"](1)
    point = project["point"]()
    tree = approvals.tree_of(head)
    command = expected_record(head, point)
    name = approvals.record_name(tree, command)
    commit = approvals.record_commit(
        {"tree": tree, "head": head, "command": command, "env": {}, "time": None}
    )
    ref = ref_format.format(name)
    git_in(Path.cwd(), "push", "-q", "origin", f"{commit}:{ref}")
    words = approvals.tests_record_words(point, head)
    assert approvals.gate_record(head, words) == 1
    assert "its message lacks" in capsys.readouterr().out
    found, reason = approvals.queue_recorded(head, point)
    assert not found and "under another key" not in reason, reason


def test_local_ci_reads_at_merge_base_after_main_moves(project):
    project["start"]()
    head = project["pr"](1)
    point = project["point"]()
    repo = Path.cwd()
    git_in(repo, "checkout", "-q", "main")
    (repo / "moved.py").write_text("x = 1\n")
    git_in(repo, "add", "moved.py")
    git_in(repo, "commit", "-qm", "main moves")
    git_in(repo, "push", "-q", "origin", "main")
    git_in(repo, "checkout", "-q", "pr1")
    assert approvals.main(["local-ci", "--record", "--base", "origin/main"]) == 0
    found, reason = approvals.queue_recorded(head, point)
    assert found, reason


def test_unrelated_explicit_base_falls_back_to_rev(project):
    project["start"]()
    project["pr"](1)
    repo = Path.cwd()
    tree = git_in(repo, "rev-parse", "HEAD^{tree}").strip()
    orphan = git_in(repo, "commit-tree", tree, "-m", "unrelated").strip()
    assert approvals.selection_base(orphan) == orphan
    assert approvals.selection_base("missing-review-rev") is None


def test_rerun_uses_red_runs_explicit_base_for_fix_detection(worker, capsys):
    red = red_head(worker)
    repo = worker["repo"]
    git_in(repo, "checkout", "-q", "-b", "newer", "main")
    worker["commit"]("base_only.py", "value = 1\n")
    git_in(repo, "push", "-q", "origin", "newer:main")
    git_in(repo, "checkout", "-q", "-b", "red-on-newer", red)
    git_in(repo, "rebase", "-q", "newer")
    rebased_red = git_in(repo, "rev-parse", "HEAD").strip()
    git_in(repo, "checkout", "-q", "work")
    Path(worker["failed"]).write_text('{"failed": ["base_only.py::test_value"], "selected": []}')
    base = git_in(repo, "rev-parse", "newer").strip()
    assert approvals.fix_since(rebased_red, base) == set()
    assert (
        approvals.main(["rerun-tests", worker["failed"], "--red", rebased_red, "--base", base]) == 0
    )
    reason = capsys.readouterr().err
    assert "nothing changed reselects" in reason, (reason, worker["ran"]())


def test_a_fix_that_rewrites_the_pr_history_still_reruns_the_failed_tests_file(worker, capsys):
    """F4: red changed app.py and other.py; the rewrite keeps only other.py, so red is no longer an ancestor. The fix
    path must diff against the red SHA itself: against its merge base with HEAD, app.py (back at main's contents)
    drops out and the failed test goes unrun."""
    red = red_head(worker)
    repo = worker["repo"]
    git_in(repo, "checkout", "-q", "-B", "work", "main")
    worker["commit"]("other.py", "other = 2\n")
    worker["set_loop"](f"checks:\n  affected: {worker['selector']}\n")
    git_in(repo, "add", "-A")
    git_in(repo, "commit", "-qm", "loop")
    assert red not in git_in(repo, "rev-list", "HEAD").split()  # the rewrite dropped the red head
    assert approvals.main(["rerun-tests", worker["failed"], "--red", red]) == 0
    assert "selected app.py" in worker["ran"](), (worker["ran"](), capsys.readouterr().err)
