"""approvals.py narrowed mode (#1422): .gatekeeper.yml's `checks.affected` command gates every head and a `ci: false`
project's ready head, against an explicit base or the merge base; without it every gate is full, and a narrowed pass
never stands for a full one. `land` runs none of it (#1872)."""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path
from typing import Any

import pytest
from approvals_harness import approvals, git_in
from test_approvals import put_policy

# a selector: the files changed since the base it reads from GATE_BASE, logged with that base, so a test reads both
SELECTOR = """import os, pathlib, subprocess, sys
base = os.environ["GATE_BASE"]
changed = subprocess.run(["git", "diff", "--name-only", base, "HEAD"], capture_output=True, text=True, check=True).stdout.split()
log = pathlib.Path(__file__).parent / "ran.log"
log.open("a").write(f"selected {' '.join(changed) or 'nothing'} against {base}\\n")
"""

# a stand-in `mise` that logs its arguments and whether the base variable reached it
MISE = """#!/bin/sh
echo "mise $* base=${GATE_BASE:-unset}" >> "$(dirname "$0")/ran.log"
"""


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """A clone of an origin holding `main`, on a branch `work` with one code commit, a stand-in `mise` and a selector
    beside it (outside the tree, so a run leaves the checkout clean), .gatekeeper.yml read from the working tree.
    `loop(text)` writes and commits .gatekeeper.yml on `main` (pushed) and on `work`; `ran()` lists what the selector and `mise` logged."""
    origin, work = tmp_path / "origin.git", tmp_path / "repo"
    git_in(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    git_in(tmp_path, "clone", "-q", str(origin), str(work))
    git_in(work, "config", "user.email", "loop@example.com")
    git_in(work, "config", "user.name", "loop")
    git_in(work, "checkout", "-q", "-b", "main")
    work.mkdir(parents=True, exist_ok=True)
    (work / "app.py").write_text("value = 1\n")
    put_policy(work, "")
    git_in(work, "add", "-A")
    git_in(work, "commit", "-qm", "base")
    git_in(work, "push", "-q", "-u", "origin", "main")
    git_in(work, "remote", "set-head", "origin", "main")
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "selector.py").write_text(SELECTOR)
    (tools / "mise").write_text(MISE)
    (tools / "mise").chmod((tools / "mise").stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.delenv("GATE_BASE", raising=False)
    monkeypatch.setenv(approvals.WORKING_TREE_POLICY, "1")
    monkeypatch.chdir(work)
    log = tools / "ran.log"
    selector = f"{sys.executable} {tools / 'selector.py'}"

    def loop(text: str) -> None:
        for branch in ("main", "work"):
            git_in(work, "checkout", "-q", branch)
            put_policy(work, text.replace("SELECTOR", selector))
            git_in(work, "commit", "-q", "--allow-empty", "-am", "policy")
        git_in(work, "push", "-q", "origin", "main")
        log.unlink(missing_ok=True)

    git_in(work, "checkout", "-q", "-b", "work")
    (work / "app.py").write_text("value = 2\n")
    git_in(work, "commit", "-qam", "change")
    return {
        "work": work,
        "tools": tools,
        "loop": loop,
        "ran": lambda: log.read_text().splitlines() if log.exists() else [],
        "base": lambda: git_in(work, "rev-parse", "origin/main").strip(),
        "head": lambda: git_in(work, "rev-parse", "HEAD").strip(),
    }


def merge_base(repo: dict[str, Any]) -> str:
    """The commit `--base origin/main` selects against: its merge base with HEAD, not main's tip (#4334). `loop`
    commits the policy on `main` and `work` apart, so the two differ here."""
    return git_in(repo["work"], "merge-base", repo["base"](), "HEAD").strip()


def pull(repo: dict[str, Any]) -> dict[str, Any]:
    return {"number": 7, "headRefOid": repo["head"](), "baseRefName": "main"}


# --- affected-tests: an explicit base, an unresolvable one, no selector ---


def test_an_explicit_base_overrides_the_merge_base(repo: dict[str, Any]) -> None:
    repo["loop"]("checks:\n  affected: SELECTOR\n")
    first = git_in(repo["work"], "rev-parse", "HEAD~2").strip()  # before the policy and the change
    assert approvals.main(["affected-tests", "--base", first]) == 0
    assert repo["ran"]() == [f"selected .gatekeeper.yml app.py against {first}"]


def test_a_base_git_cannot_resolve_selects_against_the_merge_base(
    repo: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    """#2217: a base git can't resolve falls back to the merge base with the branch's base, never to nothing."""
    repo["loop"]("checks:\n  affected: SELECTOR\n")
    merge_base = git_in(repo["work"], "merge-base", "origin/main", "HEAD").strip()
    assert approvals.main(["affected-tests", "--base", "0" * 40]) == 0
    assert repo["ran"]() == [f"selected .gatekeeper.yml app.py against {merge_base}"]
    said = capsys.readouterr().err
    assert f"the base {'0' * 40} is no commit here: it selects against the merge base" in said


def test_without_the_line_or_select_the_full_check_runs(
    repo: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    """#2217: no selector and no `select` cut can narrow the change, so the project's full check runs."""
    repo["loop"]("")
    assert approvals.main(["affected-tests", "--base", "0" * 40]) == 0
    assert repo["ran"]() == ["mise run check base=unset"]
    assert "the project's full check runs" in capsys.readouterr().err


def test_a_base_variable_written_on_the_line_never_overrides_the_narrowed_base(
    repo: dict[str, Any],
) -> None:
    repo["loop"]("checks:\n  affected: GATE_BASE=elsewhere SELECTOR\n")
    base = merge_base(repo)
    assert approvals.main(["affected-tests", "--base", repo["base"]()]) == 0
    assert repo["ran"]() == [f"selected .gatekeeper.yml app.py against {base}"]
    with approvals.narrowed_to(base):
        assert approvals.gate()[2] == {"GATE_BASE": base}


# --- the narrowed gate's command, key and description ---


def test_a_narrowed_gate_is_keyed_by_command_and_base_and_never_equals_a_full_one(
    repo: dict[str, Any],
) -> None:
    repo["loop"]("checks:\n  affected: mise run check-fast\n")
    full = approvals.gate()[0]
    base = repo["base"]()
    with approvals.narrowed_to(base):
        command, words, sets = approvals.gate()
        other = approvals.narrowed_gate()
    with approvals.narrowed_to("c" * 40):
        moved = approvals.gate()[0]
    assert (words, sets) == (["mise", "run", "check-fast"], {"GATE_BASE": base})
    assert command == f"GATE_BASE={base} mise run check-fast (narrowed)" and other is not None
    assert len({full, command, moved}) == 3
    assert approvals.narrowed_base(command) == base and approvals.narrowed_base(full) is None
    tree, commit = "e" * 40, "f" * 40
    said = approvals.described(tree, commit, command)
    assert said == f"Tree {tree} on {commit[:12]}: narrowed vs {base[:12]}: mise run check-fast"
    long = f"GATE_BASE={base} mise run {'x' * 120} (narrowed)"
    assert approvals.described(tree, commit, long).endswith(
        f"narrowed vs {base[:12]}, sha256 {approvals.gate_key(long)}"
    )


def test_no_gate_command_can_take_the_narrowed_form(repo: dict[str, Any]) -> None:
    """command_line refuses `(`, and quotes a quoted one, so a full gate's command never ends in ` (narrowed)`."""
    with pytest.raises(approvals.Refused):
        approvals.command_line("mise run check (narrowed)", "gate")
    assert not approvals.command_line("mise run check '(narrowed)'", "gate")[0].endswith(
        approvals.NARROWED
    )


def test_without_the_selector_every_gate_is_full(repo: dict[str, Any]) -> None:
    repo["loop"]("")
    with approvals.narrowed_to(repo["base"]()):
        assert approvals.narrowed_gate() is None
        assert approvals.gate()[0] == "mise run check:all"


def test_two_gate_steps_keep_their_steps_under_a_narrowed_base(repo: dict[str, Any]) -> None:
    repo["loop"](
        "checks:\n  affected: SELECTOR\n  steps:\n"
        "    - name: lint\n      command: mise run lint\n      where: any\n"
        "    - name: unit\n      command: mise run unit\n      where: any\n"
    )
    with approvals.narrowed_to(repo["base"]()):
        assert [step["command"] for step in approvals.gate_plan()] == [
            "mise run lint",
            "mise run unit",
        ]
        assert approvals.narrowed_gate() is None
        assert approvals.gate()[0] == "lint: mise run lint; unit: mise run unit"


def test_one_gate_step_beside_an_on_demand_step_is_the_narrowed_gate(repo: dict[str, Any]) -> None:
    """The narrowed run stands in for the one step the gate needs; the on-demand step stays, run only when named (#4060)."""
    repo["loop"](
        "checks:\n  affected: SELECTOR\n  steps:\n"
        "    - name: unit\n      command: mise run unit\n      where: host\n"
        "    - name: reference\n      command: mise run reference\n      where: any\n      on_demand: true\n"
    )
    with approvals.narrowed_to(base := repo["base"]()):
        narrowed = approvals.narrowed_gate()
        assert narrowed is not None and narrowed[0].endswith(approvals.NARROWED)
        plan = approvals.gate_plan()
        assert [(step["command"], step["legacy"], step["where"]) for step in plan] == [
            (narrowed[0], True, "host")
        ]
        assert [step["name"] for step in approvals.gate_plan(every=True)] == [
            approvals.WHOLE,
            "reference",
        ]
        assert approvals.gate()[0] == narrowed[0] and f"GATE_BASE={base}" in narrowed[0]
    assert [step["command"] for step in approvals.gate_plan()] == [
        "mise run unit"
    ]  # unnarrowed: the step itself


def test_the_narrowed_run_keeps_its_steps_unkeyed_and_drops_its_paths(repo: dict[str, Any]) -> None:
    """`select.unkeyed` naming the step keeps the narrowed run in its place unkeyed, as naming `gate` does without
    `gate_steps`; its `paths` go, since the narrowed run is keyed by the tree and base (#4064)."""
    repo["loop"](
        "checks:\n  affected: SELECTOR\n  steps:\n"
        "    - name: unit\n      command: mise run unit\n      where: any\n      paths: [app.py]\n"
        "    - name: reference\n      command: mise run reference\n      where: any\n      on_demand: true\n"
        "select:\n  unkeyed: [unit]\n"
    )
    with approvals.narrowed_to(repo["base"]()):
        assert [(step["unkeyed"], step["paths"]) for step in approvals.gate_plan()] == [
            (True, None)
        ]


# --- land's batch gate ---


def batch_of(repo: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Two PR heads pushed to origin, each adding one file to `main`'s tip, as `land` reads them: candidates_of names
    them, and merges, the GitHub part, is replaced by a log of what it was given."""
    work, pulls = repo["work"], []
    for number, name in ((7, "b.py"), (8, "c.py")):
        git_in(work, "checkout", "-q", "-b", f"pr{number}", "origin/main")
        (work / name).write_text("x = 1\n")
        git_in(work, "add", name)
        git_in(work, "commit", "-qm", name)
        git_in(work, "push", "-q", "origin", f"pr{number}")
        pulls.append(
            {
                "number": number,
                "headRefOid": repo["head"](),
                "baseRefName": "main",
                "isDraft": False,
            }
        )
    git_in(work, "checkout", "-q", "work")
    monkeypatch.setattr(approvals, "candidates_of", lambda named, *_a: (named, {}, {}))
    merged: list[tuple[Any, ...]] = []
    monkeypatch.setattr(approvals, "merges", lambda *args: merged.append(args))
    repo["merged"] = merged
    return pulls


@pytest.mark.parametrize("working_tree", [True, False])
@pytest.mark.parametrize("required", [set(), {"qualify"}])
@pytest.mark.parametrize("loop", ["checks:\n  affected: SELECTOR\n"])
def test_land_merges_the_batch_with_no_gate_command_run(
    repo: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    working_tree: bool,
    required: set[str],
    loop: str,
) -> None:
    """#1872: with no merge queue, land merges the batch on the verifier's record: neither the selector nor the
    `gate` line runs, in narrowed mode or under `ci: false`, with or without a required check, with or without a
    working tree, and no recorded pass is asked for."""
    repo["loop"](loop)
    pulls = batch_of(repo, monkeypatch)
    if not working_tree:
        monkeypatch.setattr(approvals, "policy_ref", lambda _root: "refs/remotes/origin/main")
    monkeypatch.setattr(
        approvals, "ran_step", lambda *_a, **_k: pytest.fail("land ran a gate step")
    )
    monkeypatch.setattr(approvals, "run_steps", lambda *_a, **_k: pytest.fail("land ran the gate"))
    assert approvals.local_queue(pulls, "main", None, None, required) == (0, False)
    assert repo["ran"]() == []
    [(landed, *_)] = repo["merged"]
    assert [pull["number"] for pull, _ in landed] == [7, 8]


def test_a_narrowed_record_against_a_base_is_found_by_status(
    repo: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    repo["loop"]("checks:\n  affected: SELECTOR\n")
    base = merge_base(repo)
    assert approvals.main(["local-ci", "--record", "--base", repo["base"]()]) == 0
    head = repo["head"]()
    # the files a detached run leaves (detach): its exit and the commands it had to pass
    _, _, exit_file = approvals.run_files(head)
    exit_file.write_text("0")
    with approvals.narrowed_to(base):
        approvals.ran_command_file(head).write_text(approvals.gate()[0])
    capsys.readouterr()
    assert approvals.main(["local-ci", "--status", head]) == 0
    assert f"narrowed against {base}" in capsys.readouterr().out


def test_with_ci_a_record_without_base_stays_full(repo: dict[str, Any]) -> None:
    repo["loop"]("checks:\n  affected: SELECTOR\n")
    assert approvals.main(["local-ci", "--record"]) == 0
    assert repo["ran"]() == ["mise run check:all base=unset"]
    assert approvals.main(["local-ci", "--record", "--base", repo["base"]()]) == 0
    assert repo["ran"]()[-1] == f"selected .gatekeeper.yml app.py against {merge_base(repo)}"


def test_a_record_against_a_base_git_cannot_resolve_says_it_runs_the_full_check(
    repo: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    """local-ci, unlike affected-tests, falls back to the full gate on an unresolvable base, and says so."""
    repo["loop"]("checks:\n  affected: SELECTOR\n")
    assert approvals.main(["local-ci", "--record", "--base", "0" * 40]) == 0
    assert repo["ran"]() == ["mise run check:all base=unset"]
    assert "no base to narrow against: running the full check" in capsys.readouterr().err


# --- check build's line ---


@pytest.mark.parametrize(
    ("text", "said"),
    [
        ("", True),
        ("checks:\n  affected: SELECTOR\n", False),
    ],
    ids=["no selector", "selector"],
)
def test_check_build_says_when_every_gate_runs_the_full_check(
    repo: dict[str, Any],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    text: str,
    said: bool,
) -> None:
    repo["loop"](text)
    monkeypatch.setattr(
        approvals, "unbuilt", lambda *_a: 0
    )  # the spec check is GitHub's; the line is `check`'s
    assert approvals.main(["check", "build", "--issue", "1"]) == 0
    line = ".gatekeeper.yml has no `checks.affected`, so every gate runs the full check"
    assert (line in capsys.readouterr().err) is said


def pr_ready(repo: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """`local-ci 7 --run` against a stand-in GitHub: the PR's head, base and the comments it posts."""
    head = repo["head"]()
    monkeypatch.setattr(approvals, "settled_head", lambda pr, want: head)
    monkeypatch.setattr(approvals, "pull_status", lambda pr: {"baseRefName": "main"})
    monkeypatch.setattr(approvals, "base_branch", lambda pr: "main")
    posted: list[str] = []
    monkeypatch.setattr(approvals, "comment", lambda pr, body: posted.append(body))
    return posted


def test_local_ci_for_a_pr_on_a_project_with_ci_is_not_narrowed(
    repo: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """CI runs the selector on the PR; the narrowed record is only `ci: false`'s gate of record."""
    repo["loop"]("checks:\n  affected: SELECTOR\n")
    posted = pr_ready(repo, monkeypatch)
    assert approvals.main(["local-ci", "7", "--run"]) == 0
    assert repo["ran"]() == ["mise run check:all base=unset"]
    assert "(narrowed)" not in posted[0]


def test_local_ci_base_without_record_is_refused(
    repo: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo["loop"]("checks:\n  affected: SELECTOR\n")
    pr_ready(repo, monkeypatch)
    assert approvals.main(["local-ci", "7", "--run", "--base", repo["base"]()]) != 0
    assert "local-ci --base goes with --record" in capsys.readouterr().out
    assert repo["ran"]() == []


# a stateful selector with no state (a fresh clone, a cloud VM, a CI runner): it logs the variables it got beyond the
# caller's and whether the checkout held any untracked or ignored file, selects every test and exits with its own result
NO_STATE = """import json, os, pathlib, subprocess, sys
caller = set(json.loads(os.environ["CALLER_ENV"]))
extra = sorted(set(os.environ) - caller)
listed = subprocess.run(["git", "status", "--porcelain", "--ignored", "--untracked-files=all"], capture_output=True, text=True, check=True).stdout
log = pathlib.Path(sys.argv[1])
log.write_text(json.dumps({"extra": extra, "listed": listed, "base": os.environ.get("GATE_BASE")}))
sys.exit(4)
"""


def test_a_selector_without_state_gets_only_the_base_and_its_own_result_stands(
    repo: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`affected-tests` hands the command a clean checkout and the base variable (beside the host gate slot's own),
    nothing else the pack provides: a selector with no state selects everything and its exit passes through."""
    import json

    script, log = tmp_path / "no_state.py", tmp_path / "no_state.json"
    script.write_text(NO_STATE)
    repo["loop"](f"checks:\n  affected: {sys.executable} {script} {log}\n")
    monkeypatch.setenv("CALLER_ENV", json.dumps(sorted(os.environ) + ["CALLER_ENV"]))
    pack_only = {"GATE_BASE", "GATE_JOBS", approvals.SLOT_HELD, "AGENT_JOB_ID"}
    merge_base = git_in(repo["work"], "merge-base", "origin/main", "HEAD").strip()
    assert approvals.main(["affected-tests"]) == 4
    seen = json.loads(log.read_text())
    assert set(seen["extra"]) <= pack_only and "GATE_BASE" in seen["extra"]
    assert seen["listed"] == "" and seen["base"] == merge_base
