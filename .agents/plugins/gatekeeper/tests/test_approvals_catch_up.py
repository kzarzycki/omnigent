"""approvals.py: a verdict and a go carry to a head that only takes the base in with no hand edit (#1314), by one
mechanical proof, `catch_up`: `git range-diff` for a rebase, `git show --remerge-diff` for a merge of the base."""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest
from approvals_harness import approvals

BODY = "".join(f"line {n}\n" for n in range(1, 11))
Repo = Callable[..., str]


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Repo:
    """`repo(*git args)` runs git in a fresh repo whose `main` holds app.py, and returns its output."""
    monkeypatch.chdir(tmp_path)
    who = ("-c", "commit.gpgsign=false", "-c", "user.name=T", "-c", "user.email=t@example.com")

    def run(*args: str) -> str:
        return subprocess.run(
            ["git", *who, *args], cwd=tmp_path, check=True, capture_output=True, text=True
        ).stdout.strip()

    run("init", "-q", "-b", "main")
    (tmp_path / "app.py").write_text(BODY)
    run("add", "-A")
    run("commit", "-qm", "base")

    def write(name: str, text: str, message: str) -> str:
        (tmp_path / name).write_text(text)
        run("add", "-A")
        run("commit", "-qm", message)
        return run("rev-parse", "HEAD")

    run.write = write  # type: ignore[attr-defined]
    return run


def pr(repo: Repo, head: str, tip: str | None = None) -> dict[str, str]:
    return {
        "headRefOid": head,
        "baseRefOid": tip or repo("rev-parse", "main"),
        "baseRefName": "main",
    }


def feature(repo: Repo) -> str:
    """The PR's two commits on a branch off main: the verified head."""
    repo("switch", "-qc", "feature")
    repo.write("app.py", BODY.replace("line 10\n", "line 10, feature\n"), "one")  # type: ignore[attr-defined]
    return repo.write("b.txt", "b\n", "two")  # type: ignore[attr-defined]


def moved(repo: Repo, name: str = "other.txt", text: str = "main moved\n") -> str:
    repo("switch", "-q", "main")
    return repo.write(name, text, f"main moves {name}")  # type: ignore[attr-defined]


def test_a_clean_rebase_carries(repo: Repo) -> None:
    old = feature(repo)
    tip = moved(repo)
    repo("switch", "-q", "feature")
    repo("rebase", "-q", "main")
    proof = approvals.catch_up(pr(repo, repo("rev-parse", "HEAD"), tip), old)
    assert proof and "git range-diff" in proof


def test_a_clean_merge_of_main_carries(repo: Repo) -> None:
    old = feature(repo)
    tip = moved(repo)
    repo("switch", "-q", "feature")
    repo("merge", "-q", "--no-ff", "-m", "take main in", "main")
    proof = approvals.catch_up(pr(repo, repo("rev-parse", "HEAD"), tip), old)
    assert proof and "--remerge-diff" in proof


def test_two_merges_of_main_carry(repo: Repo) -> None:
    """A PR branch updated twice by merging its base in, as the loop updates one, keeps the old head's verdict."""
    old = feature(repo)
    moved(repo)
    repo("switch", "-q", "feature")
    repo("merge", "-q", "--no-ff", "-m", "take main in", "main")
    tip = moved(repo, "third.txt", "main moved again\n")
    repo("switch", "-q", "feature")
    repo("merge", "-q", "--no-ff", "-m", "take main in again", "main")
    proof = approvals.catch_up(pr(repo, repo("rev-parse", "HEAD"), tip), old)
    assert proof and "--remerge-diff" in proof


def test_a_merge_with_a_hand_resolved_conflict_carries_nothing(repo: Repo) -> None:
    old = feature(repo)
    tip = moved(repo, "app.py", BODY.replace("line 10\n", "line 10, main\n"))
    repo("switch", "-q", "feature")
    subprocess.run(["git", "merge", "--no-ff", "-q", "main"], capture_output=True, check=False)
    (Path("app.py")).write_text(BODY.replace("line 10\n", "line 10, both\n"))
    repo("add", "-A")
    repo("commit", "-qm", "take main in, by hand")
    assert approvals.catch_up(pr(repo, repo("rev-parse", "HEAD"), tip), old) is None


def test_a_rebase_that_changed_a_commit_carries_nothing(repo: Repo) -> None:
    old = feature(repo)
    tip = moved(repo)
    repo("switch", "-q", "feature")
    repo("rebase", "-q", "main")
    (Path("b.txt")).write_text("b, edited\n")
    repo("commit", "-qa", "--amend", "-m", "two")
    head = repo("rev-parse", "HEAD")
    assert approvals.catch_up(pr(repo, head, tip), old) is None


def test_a_new_commit_carries_nothing(repo: Repo) -> None:
    old = feature(repo)
    tip = moved(repo)
    repo("switch", "-q", "feature")
    repo("merge", "-q", "--no-ff", "-m", "take main in", "main")
    head = repo.write("c.txt", "c\n", "three")  # type: ignore[attr-defined]
    assert approvals.catch_up(pr(repo, head, tip), old) is None
    # a commit dropped: the first one alone, on the new base
    repo("switch", "-qc", "dropped", "main")
    repo("cherry-pick", old + "~1")
    assert approvals.catch_up(pr(repo, repo("rev-parse", "HEAD"), tip), old) is None


def long_rebase(repo: Repo, change: str | None) -> tuple[str, str, str]:
    """A 12-commit PR rebased onto a moved main: (old head, new head, tip). `change` edits commit 2 by hand
    ("changed"), leaves it out ("dropped") or adds a commit after it ("added"); git range-diff pads commit numbers
    of 10+ commits, so lines for the first nine start with a space."""
    repo("switch", "-qc", "feature")
    for n in range(1, 13):
        repo.write(f"f{n}.txt", f"{n}\n", f"c{n}")  # type: ignore[attr-defined]
    old = repo("rev-parse", "HEAD")
    tip = moved(repo)
    repo("switch", "-q", "feature")
    repo("rebase", "-q", "main")
    if change:
        base = repo("rev-parse", "main")
        picks = repo("rev-list", "--reverse", f"{base}..HEAD").split()
        repo("reset", "-q", "--hard", base)
        for n, commit in enumerate(picks, 1):
            if n == 2 and change == "dropped":
                continue
            repo("cherry-pick", commit)
            if n == 2 and change == "changed":
                Path("f2.txt").write_text("edited by hand\n")
                repo("commit", "-qa", "--amend", "-m", "c2")
            if n == 2 and change == "added":
                repo.write("extra.txt", "x\n", "extra")  # type: ignore[attr-defined]
    return old, repo("rev-parse", "HEAD"), tip


def test_a_rebase_of_ten_or_more_commits_carries_when_clean(repo: Repo) -> None:
    old, head, tip = long_rebase(repo, None)
    assert approvals.catch_up(pr(repo, head, tip), old)


@pytest.mark.parametrize("change", ["changed", "dropped", "added"])
def test_a_rebase_of_ten_or_more_commits_carries_nothing_for_a_change_among_the_first_nine(
    repo: Repo, change: str
) -> None:
    old, head, tip = long_rebase(repo, change)
    assert approvals.catch_up(pr(repo, head, tip), old) is None


def _stacked(repo: Repo, *, dep_merges_main: bool = False) -> tuple[str, str]:
    """A dependency branch off main (optionally merging a later main commit), then a stacked PR of two commits above
    it: returns `(stack_base, old_head)`."""
    repo("switch", "-qc", "dep")
    repo.write("dep.py", "d = 1\n", "dep one")  # type: ignore[attr-defined]
    repo.write("app.py", BODY.replace("line 9\n", "line 9, dep\n"), "dep two")  # type: ignore[attr-defined]
    if dep_merges_main:
        moved(repo, "app.py", BODY.replace("line 2\n", "line 2, main\n"))
        repo("switch", "-q", "dep")
        repo("merge", "-q", "--no-ff", "-m", "take main into dep", "main")
    stack_base = repo("rev-parse", "HEAD")
    repo("switch", "-qc", "stacked")
    repo.write("s1.txt", "one\n", "stacked one")  # type: ignore[attr-defined]
    old = repo.write("s2.txt", "two\n", "stacked two")  # type: ignore[attr-defined]
    return stack_base, old


@pytest.mark.parametrize("dep_merges_main", [False, True])
def test_a_stacked_rebase_carries_after_dependency_squash_lands(
    repo: Repo, dep_merges_main: bool
) -> None:
    """A stacked PR verified above a dependency (linear or with a merge commit of main) carries its verdict once the
    dependency squash-lands into main (even with unrelated main commits or non-overlapping later dependency commits)
    and the stacked PR rebases cleanly onto main (#3614)."""
    stack_base, old = _stacked(repo, dep_merges_main=dep_merges_main)
    # dependency gains a later non-overlapping commit before squash-landing, and main also advances
    repo("switch", "-q", "dep")
    repo.write("dep_later.py", "later = True\n", "dep three")  # type: ignore[attr-defined]
    moved(repo, "unrelated.txt", "other main change\n")
    repo("merge", "-q", "--squash", "dep")
    repo("commit", "-qm", "squash dep (#100)")
    tip = moved(repo, "after.txt", "after dep landed\n")
    repo("switch", "-q", "stacked")
    repo("rebase", "-q", "--onto", "main", stack_base)
    head = repo("rev-parse", "HEAD")
    # main moves again after the rebase so second != tip
    tip = moved(repo, "later_main.txt", "main moved after rebase\n")
    proof = approvals.catch_up(pr(repo, head, tip), old)
    assert proof and "git range-diff" in proof and stack_base[:7] in proof


def test_a_stacked_rebase_carries_nothing_before_dependency_lands(repo: Repo) -> None:
    """Rebasing a stacked PR onto main when its dependency has not landed drops unlanded commits and must not carry."""
    stack_base, old = _stacked(repo, dep_merges_main=True)
    tip = moved(repo, "unrelated.txt", "other main change\n")
    repo("switch", "-q", "stacked")
    repo("rebase", "-q", "--onto", "main", stack_base)
    assert approvals.catch_up(pr(repo, repo("rev-parse", "HEAD"), tip), old) is None


def test_a_stacked_rebase_carries_nothing_when_a_pr_commit_is_edited_or_dropped(repo: Repo) -> None:
    stack_base, old = _stacked(repo, dep_merges_main=True)
    repo("switch", "-q", "main")
    repo("merge", "-q", "--squash", "dep")
    repo("commit", "-qm", "squash dep (#100)")
    tip = repo("rev-parse", "HEAD")
    # edited PR commit
    repo("switch", "-q", "stacked")
    repo("rebase", "-q", "--onto", "main", stack_base)
    Path("s2.txt").write_text("two, edited\n")
    repo("commit", "-qa", "--amend", "-m", "stacked two")
    assert approvals.catch_up(pr(repo, repo("rev-parse", "HEAD"), tip), old) is None
    # dropped PR commit (only s2 on main, dropping s1)
    repo("switch", "-qc", "dropped-s1", "main")
    repo("cherry-pick", old)
    assert approvals.catch_up(pr(repo, repo("rev-parse", "HEAD"), tip), old) is None


def test_a_rebase_that_skips_a_conflicting_pr_commit_carries_nothing(repo: Repo) -> None:
    """A non-stacked PR whose first commit conflicts with main and is skipped during rebase must not look like a
    landed stack base."""
    old = feature(repo)  # commit 1 edits app.py line 10; commit 2 adds b.txt
    tip = moved(repo, "app.py", BODY.replace("line 10\n", "line 10, main\n"))
    repo("switch", "-qc", "skipped", "main")
    repo("cherry-pick", old)  # kept only commit 2, skipping conflicting commit 1
    assert approvals.catch_up(pr(repo, repo("rev-parse", "HEAD"), tip), old) is None


def test_a_rebase_that_drops_an_empty_first_commit_carries_nothing(repo: Repo) -> None:
    """Dropping an empty first commit leaves tree(S) == tree(first) and must not carry as a landed stack base."""
    repo("switch", "-qc", "feature")
    repo("commit", "-q", "--allow-empty", "-m", "empty one")
    old = repo.write("b.txt", "b\n", "two")  # type: ignore[attr-defined]
    tip = moved(repo)
    repo("switch", "-qc", "dropped-empty", "main")
    repo("cherry-pick", old)
    assert approvals.catch_up(pr(repo, repo("rev-parse", "HEAD"), tip), old) is None


def test_a_stacked_pr_with_a_merge_inside_its_own_commits_carries_nothing(repo: Repo) -> None:
    """A merge commit inside the dependency is fine once absorbed, but a merge commit inside the stacked PR's own
    commits above the stack base is still refused (#1497)."""
    stack_base, _ = _stacked(repo, dep_merges_main=False)
    repo("switch", "-q", "stacked")
    side = moved(repo, "side.txt", "side\n")
    repo("switch", "-q", "stacked")
    repo("merge", "-q", "--no-ff", "-m", "merge inside PR", side)
    old = repo.write("s3.txt", "three\n", "stacked three")  # type: ignore[attr-defined]
    repo("switch", "-q", "main")
    repo("merge", "-q", "--squash", "dep")
    repo("commit", "-qm", "squash dep (#100)")
    tip = repo("rev-parse", "HEAD")
    repo("switch", "-qc", "rebased", "main")
    for commit in repo(
        "rev-list", "--first-parent", "--no-merges", "--reverse", f"{stack_base}..{old}"
    ).split():
        repo("cherry-pick", commit)
    assert approvals.catch_up(pr(repo, repo("rev-parse", "HEAD"), tip), old) is None


def test_a_stacked_rebase_adding_a_commit_or_diverging_dependency_carries_nothing(
    repo: Repo,
) -> None:
    """Adding a commit after a stacked rebase, squash-landing the dependency with an extra edit, or
    reverting the landed dependency on main each prevent carry."""
    stack_base, old = _stacked(repo, dep_merges_main=False)
    repo("switch", "-q", "main")
    repo("merge", "-q", "--squash", "dep")
    repo("commit", "-qm", "squash dep (#100)")
    tip = repo("rev-parse", "HEAD")

    # added commit on stacked PR after rebase
    repo("switch", "-q", "stacked")
    repo("rebase", "-q", "--onto", "main", stack_base)
    repo.write("s3.txt", "added\n", "added")  # type: ignore[attr-defined]
    assert approvals.catch_up(pr(repo, repo("rev-parse", "HEAD"), tip), old) is None

    # dependency squash reverted on main before rebase
    repo("switch", "-q", "main")
    repo("revert", "--no-edit", tip)
    reverted_tip = repo("rev-parse", "HEAD")
    repo("switch", "-qc", "rebased-after-revert", "main")
    for commit in repo("rev-list", "--reverse", f"{stack_base}..{old}").split():
        repo("cherry-pick", commit)
    assert approvals.catch_up(pr(repo, repo("rev-parse", "HEAD"), reverted_tip), old) is None


def test_a_dependency_squash_with_an_extra_edit_to_a_dependency_file_carries_nothing(
    repo: Repo,
) -> None:
    """When the dependency squash on main changed a file differently from stack_base, merge-tree
    does not match second's tree and catch_up fails closed."""
    stack_base, old = _stacked(repo, dep_merges_main=False)
    repo("switch", "-q", "main")
    repo("merge", "-q", "--squash", "dep")
    Path("dep.py").write_text("d = 2\n")
    repo("add", "-A")
    repo("commit", "-qm", "squash dep with a fix (#100)")
    tip = repo("rev-parse", "HEAD")
    repo("switch", "-q", "stacked")
    repo("rebase", "-q", "--onto", "main", stack_base)
    assert approvals.catch_up(pr(repo, repo("rev-parse", "HEAD"), tip), old) is None


def test_a_clean_rebase_dropping_a_commit_already_on_main_verbatim_carries(repo: Repo) -> None:
    """When main already holds a PR's leading commit verbatim (e.g. cherry-picked or folded into a
    dependency squash), git rebase drops it and every remaining commit matches `=` with nothing
    unreviewed; the proof names the absorbed commit rather than claiming a landed base (#3614)."""
    old = feature(repo)  # commit 1 edits app.py line 10; commit 2 adds b.txt
    first_pr_commit = repo("rev-parse", f"{old}~1")
    tip = moved(repo, "app.py", BODY.replace("line 10\n", "line 10, feature\n"))
    repo("switch", "-q", "feature")
    repo("rebase", "-q", "main")
    head = repo("rev-parse", "HEAD")
    proof = approvals.catch_up(pr(repo, head, tip), old)
    assert proof and f"absorbed commit {first_pr_commit[:7]}" in proof


def test_a_stacked_rebase_dropping_a_leading_commit_folded_into_the_dependency_squash_carries(
    repo: Repo,
) -> None:
    """When the dependency squash on main also includes the stacked PR's leading commit verbatim,
    rebasing drops that commit and the remaining PR commits carry above the absorbed commit."""
    stack_base, old = _stacked(repo, dep_merges_main=False)
    first_stacked = repo("rev-parse", f"{old}~1")
    repo("switch", "-q", "main")
    repo("merge", "-q", "--squash", "dep")
    Path("s1.txt").write_text("one\n")
    repo("add", "-A")
    repo("commit", "-qm", "squash dep plus s1 (#100)")
    tip = repo("rev-parse", "HEAD")
    repo("switch", "-q", "stacked")
    repo("rebase", "-q", "--onto", "main", stack_base)
    head = repo("rev-parse", "HEAD")
    proof = approvals.catch_up(pr(repo, head, tip), old)
    assert proof and f"absorbed commit {first_stacked[:7]}" in proof


def test_a_replayed_reverted_main_commit_via_rebase_onto_carries_nothing(repo: Repo) -> None:
    """When a PR branched off main commit M, M is reverted on main, and the PR rebases
    `--onto main M~1` (replaying M above its revert before the PR's own commits), `_stack_base`
    must not step below `first` into `main` via `merge-base --all` and `catch_up` returns None (#3623)."""
    main_commit = moved(repo, "m.txt", "from M\n")
    old = feature(repo)
    repo("switch", "-q", "main")
    repo("revert", "--no-edit", main_commit)
    tip = repo("rev-parse", "HEAD")
    repo("switch", "-q", "feature")
    repo("rebase", "-q", "--onto", "main", f"{main_commit}~1")
    head = repo("rev-parse", "HEAD")
    assert approvals.catch_up(pr(repo, head, tip), old) is None
