"""approvals.py: a `gate_steps` step whose `select` does not pick the head gets a skip record, keyed by the head's
tree, its merge base and the setting, which `local-ci`, `gate-record` and `land` count as the step's pass (#3745)."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest
from approvals_harness import approvals, committed, gatekeeper_md, git_in, pull

STEP = """import pathlib, sys
name, runs = sys.argv[1], pathlib.Path(sys.argv[2])
runs.open("a").write(name + "\\n")
"""
# the selector, committed in the repo: picks the step (exit 0) when the head changes a file under app/ against
# GATE_BASE, else exits 10; it logs what it was asked and where it ran
SELECT = """import os, pathlib, subprocess, sys
base, head = os.environ["GATE_BASE"], os.environ["GATE_HEAD"]
pathlib.Path(sys.argv[1]).open("a").write(f"{base} {head} {os.getcwd()} {os.environ['GATE_STEP']}\\n")
changed = subprocess.run(["git", "diff", "--name-only", base, head], capture_output=True, text=True).stdout.split()
print("app changed" if any(path.startswith("app/") for path in changed) else "no app change")
sys.exit(0 if any(path.startswith("app/") for path in changed) else 10)
"""
POLICY = ".gatekeeper.yml"
# the real read: conftest.py's autouse `_land_heads_recorded` stubs approvals.head_recorded to True, so the name is
# taken here, at import, before the fixture replaces it
HEAD_RECORDED = approvals.head_recorded


def policy(commands: dict[str, str], select: str, where: str = "any", extra: str = "") -> str:
    """`lint` runs on every head; `build` runs only where its `select` picks the head."""
    return gatekeeper_md(
        "loop:\n  gate_steps:\n"
        f"    - name: lint\n      command: {commands['lint']}\n      where: any\n"
        f"    - name: build\n      command: {commands['build']}\n      where: {where}\n"
        f"      select: {select}\n{extra}"
    )


@pytest.fixture
def picked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, refs: dict[str, dict[str, Any]]
) -> dict[str, Any]:
    """A clean checkout whose first commit, the base every head is judged against (skip_base), holds the policy and
    the selector `tools/select.py`; `commit(files)` commits on top and returns the new head."""
    repo, runs, asked, script = (
        tmp_path / "repo",
        tmp_path / "runs.log",
        tmp_path / "asked.log",
        tmp_path / "step.py",
    )
    script.write_text(STEP)
    committed(repo)
    commands = {name: f"{sys.executable} {script} {name} {runs}" for name in ("lint", "build")}
    select = f"{sys.executable} tools/select.py {asked}"

    def commit(files: dict[str, str]) -> str:
        for name, text in files.items():
            (repo / name).parent.mkdir(parents=True, exist_ok=True)
            (repo / name).write_text(text)
        git_in(repo, "add", "-A")
        git_in(repo, "commit", "-qm", "change")
        return git_in(repo, "rev-parse", "HEAD").strip()

    monkeypatch.setattr(
        approvals, "project", lambda: (None, approvals.Policy((repo / POLICY).read_text()))
    )
    monkeypatch.setattr(approvals, "one_repo", lambda: None)
    monkeypatch.chdir(repo)
    base = commit(
        {
            "app/main.py": "value = 1\n",
            "docs/readme.md": "# app\n",
            "tools/select.py": SELECT,
            POLICY: policy(commands, select),
        }
    )
    bases = {"base": base}
    monkeypatch.setattr(approvals, "skip_base", lambda _head: bases["base"])
    return {
        "repo": repo,
        "base": base,
        "bases": bases,
        "commands": commands,
        "select": select,
        "commit": commit,
        "head": lambda: git_in(repo, "rev-parse", "HEAD").strip(),
        "tree": lambda: git_in(repo, "rev-parse", "HEAD^{tree}").strip(),
        "ran": lambda: runs.read_text().split() if runs.exists() else [],
        "asked": lambda: (
            [line.split() for line in asked.read_text().splitlines()] if asked.exists() else []
        ),
    }


def build_step() -> dict[str, Any]:
    return next(one for one in approvals.gate_plan(every=True) if one["name"] == "build")


def test_a_step_its_select_does_not_pick_gets_a_skip_record_that_land_counts(
    picked: dict[str, Any], refs: dict[str, dict[str, Any]], capsys: pytest.CaptureFixture[str]
) -> None:
    head = picked["commit"]({"docs/readme.md": "# app, reworded\n"})
    assert approvals.main(["local-ci", "--record"]) == 0
    assert picked["ran"]() == ["lint"]  # build never ran
    out = capsys.readouterr().out
    assert (
        f"build: not selected for {head[:12]} against {picked['base'][:12]}: no app change" in out
    )
    assert "Local check passed on" in out and "no pass on the whole gate" not in out
    skip = approvals.skip_command(build_step(), picked["base"])
    assert {one["command"] for one in refs.values()} == {picked["commands"]["lint"], skip}
    [record] = [one for one in refs.values() if one["command"] == skip]
    assert (record["tree"], record["head"], record["step"]) == (picked["tree"](), head, "build")
    # every reader counts it as the step's pass: reusable, gate-record and land's head_recorded
    whole = approvals.reusable(head)
    assert whole is not None and [one["step"] for one in whole["steps"]] == ["lint", "build"]
    assert whole["steps"][1]["skipped"] == picked["base"]
    capsys.readouterr()
    assert approvals.main(["gate-record", head]) == 0
    assert f"not selected: `{picked['commands']['build']}`" in capsys.readouterr().out
    assert HEAD_RECORDED({**pull(), "number": 7, "headRefOid": head})
    # the selector ran from the base, with the base, head and step named
    [[base, asked_head, cwd, step]] = picked["asked"]()
    assert (base, asked_head, step) == (picked["base"], head, "build")
    assert Path(cwd) != picked["repo"]


def test_a_second_run_reuses_the_skip_record_without_asking_the_selector_again(
    picked: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    picked["commit"]({"docs/readme.md": "# again\n"})
    assert approvals.main(["local-ci", "--record", "--step", "build"]) == 0
    assert picked["ran"]() == [] and len(picked["asked"]()) == 1
    capsys.readouterr()
    assert approvals.main(["local-ci", "--record", "--step", "build"]) == 0
    assert len(picked["asked"]()) == 1 and picked["ran"]() == []
    assert "build: not selected against" in capsys.readouterr().out


def test_a_head_that_changes_what_the_step_covers_runs_it(
    picked: dict[str, Any], refs: dict[str, dict[str, Any]], capsys: pytest.CaptureFixture[str]
) -> None:
    head = picked["commit"]({"app/main.py": "value = 2\n"})
    assert approvals.main(["local-ci", "--record"]) == 0
    assert picked["ran"]() == ["lint", "build"]
    assert f"build: selected for {head[:12]}" in capsys.readouterr().out
    assert {one["command"] for one in refs.values()} == set(picked["commands"].values())


def test_a_skip_record_counts_only_while_its_key_matches(
    picked: dict[str, Any], refs: dict[str, dict[str, Any]], capsys: pytest.CaptureFixture[str]
) -> None:
    head = picked["commit"]({"docs/readme.md": "# skip me\n"})
    tree = picked["tree"]()
    assert approvals.main(["local-ci", "--record", "--step", "build"]) == 0
    assert len(picked["asked"]()) == 1
    assert approvals.main(["gate-record", head, "--", *picked["commands"]["build"].split()]) == 0
    assert "skip record" in capsys.readouterr().out
    assert len(picked["asked"]()) == 1
    # another base (the PR merged its base in, or was rebased): the skip record no longer counts,
    # so skip_pass misses and gate-record must ask the selector again instead of reusing the record
    picked["bases"]["base"] = head
    assert approvals.skip_pass(head, tree, build_step()) is None
    capsys.readouterr()
    assert approvals.main(["gate-record", head, "--", *picked["commands"]["build"].split()]) == 0
    out = capsys.readouterr().out
    assert "not selected:" in out and "skip record" not in out
    assert len(picked["asked"]()) == 2
    picked["bases"]["base"] = picked["base"]
    # another setting (here a new `select`): its key changes, so the skip record no longer counts
    text = policy(picked["commands"], picked["select"] + " --again")
    (picked["repo"] / POLICY).write_text(text)
    assert approvals.skip_pass(head, tree, build_step()) is None
    assert approvals.main(["gate-record", head, "--", *picked["commands"]["build"].split()]) == 0
    assert len(picked["asked"]()) == 3
    # another tree: no skip record of it
    (picked["repo"] / POLICY).write_text(policy(picked["commands"], picked["select"]))
    other = picked["commit"]({"docs/readme.md": "# skip me too\n"})
    assert approvals.skip_pass(other, picked["tree"](), build_step()) is None
    assert approvals.main(["gate-record", other, "--", *picked["commands"]["build"].split()]) == 0
    assert len(picked["asked"]()) == 4


def test_the_selector_runs_from_the_base_never_the_head(
    picked: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    """A head that rewrites its selector to skip everything, and changes app/, still runs the step: the base's runs."""
    picked["commit"](
        {"tools/select.py": "import sys\nsys.exit(10)\n", "app/main.py": "value = 3\n"}
    )
    assert approvals.main(["local-ci", "--record", "--step", "build"]) == 0
    assert picked["ran"]() == ["build"]
    assert "build: selected for" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("select", "said"),
    [
        ("tools/missing.py", "its `select` did not answer"),
        ("{python} -c 'import sys; sys.exit(3)'", "its `select` exited 3"),
    ],
)
def test_a_selector_that_cannot_tell_runs_the_step(
    picked: dict[str, Any], capsys: pytest.CaptureFixture[str], select: str, said: str
) -> None:
    text = policy(picked["commands"], select.format(python=sys.executable))
    picked["base"] = picked["bases"]["base"] = picked["commit"]({POLICY: text})
    picked["commit"]({"docs/readme.md": "# new\n"})
    assert approvals.main(["local-ci", "--record", "--step", "build"]) == 0
    assert picked["ran"]() == ["build"]
    assert said in capsys.readouterr().out


def test_a_host_step_not_selected_is_skipped_in_a_cloud_session(
    picked: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The point of #3745: a docs-only head needs no host build, so a cloud session's run passes the whole gate."""
    text = policy(picked["commands"], picked["select"], where="host")
    picked["base"] = picked["bases"]["base"] = picked["commit"]({POLICY: text})
    monkeypatch.setattr(approvals, "in_cloud", lambda: True)
    head = picked["commit"]({"docs/readme.md": "# docs only\n"})
    assert approvals.main(["local-ci", "--record"]) == 0
    assert picked["ran"]() == ["lint"]
    out = capsys.readouterr().out
    assert "no pass on the whole gate" not in out and "Local check passed on" in out
    assert approvals.main(["gate-record", head]) == 0
    # a head that changes app/ leaves it for a host, as before
    picked["commit"]({"app/main.py": "value = 4\n"})
    capsys.readouterr()
    assert approvals.main(["local-ci", "--record"]) == 0
    assert "no pass on the whole gate yet" in capsys.readouterr().out


def test_a_rerun_never_skips(picked: dict[str, Any]) -> None:
    picked["commit"]({"docs/readme.md": "# rerun\n"})
    approvals.FRESH.set(True)
    try:
        assert approvals.skipped_record(picked["head"](), picked["tree"](), build_step()) is None
        assert approvals.skip_pass(picked["head"](), picked["tree"](), build_step()) is None
    finally:
        approvals.FRESH.set(False)
    assert picked["asked"]() == []


def test_a_select_with_a_shell_operator_is_refused(picked: dict[str, Any]) -> None:
    (picked["repo"] / POLICY).write_text(policy(picked["commands"], "true && true"))
    with pytest.raises(approvals.Refused, match="gate_steps.build.select"):
        approvals.gate_plan()


def test_an_unkeyed_step_never_skips_and_a_skip_record_for_it_never_counts(
    picked: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    """`select.unkeyed` steps run every time (SKILL.md): no selector run, no skip written, none read."""
    head = picked["commit"]({"docs/readme.md": "# unkeyed\n"})
    assert (
        approvals.main(["local-ci", "--record", "--step", "build"]) == 0
    )  # a skip record, while keyed
    assert picked["ran"]() == []
    text = policy(picked["commands"], picked["select"], extra='select:\n  unkeyed: ["build"]\n')
    (picked["repo"] / POLICY).write_text(text)
    step = build_step()
    assert step["unkeyed"]
    assert approvals.skip_pass(head, picked["tree"](), step) is None
    capsys.readouterr()
    assert approvals.main(["gate-record", head]) == 1
    assert "not selected" not in capsys.readouterr().out
    assert approvals.skipped_record(head, picked["tree"](), step) is None
    assert len(picked["asked"]()) == 1  # the selector was not asked again


def test_a_step_with_paths_and_select_is_skipped_by_its_record_until_its_inputs_change(
    picked: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    text = policy(picked["commands"], picked["select"], extra="      paths: [app/**]\n")
    picked["base"] = picked["bases"]["base"] = picked["commit"]({POLICY: text})
    assert build_step()["paths"] == ["app/**"]
    head = picked["commit"]({"docs/readme.md": "# paths\n"})
    assert approvals.main(["local-ci", "--record", "--step", "build"]) == 0
    assert picked["ran"]() == []
    capsys.readouterr()
    command = picked["commands"]["build"].split()
    assert approvals.main(["gate-record", head, "--", *command]) == 0
    assert "not selected:" in capsys.readouterr().out
    # a change under its `paths` is another tree, which no skip covers: gate-record finds nothing
    other = picked["commit"]({"app/main.py": "value = 9\n"})
    assert approvals.main(["gate-record", other, "--", *command]) == 1


def test_status_passes_a_run_whose_step_was_skipped(picked: dict[str, Any]) -> None:
    picked["commit"]({"docs/readme.md": "# status\n"})
    assert approvals.main(["local-ci", "--record"]) == 0
    head = picked["head"]()
    approvals.run_files(head)[2].parent.mkdir(parents=True, exist_ok=True)
    approvals.run_files(head)[2].write_text("0\n")
    approvals.ran_command_file(head).write_text(approvals.RAN["command"] + "\n")
    assert approvals.local_ci_status(head) == 0


def test_a_rerun_reads_no_skip_record_that_exists(picked: dict[str, Any]) -> None:
    picked["commit"]({"docs/readme.md": "# fresh\n"})
    assert approvals.main(["local-ci", "--record", "--step", "build"]) == 0
    head, tree = picked["head"](), picked["tree"]()
    assert approvals.skip_pass(head, tree, build_step()) is not None
    token = approvals.FRESH.set(True)
    try:
        assert approvals.skip_pass(head, tree, build_step()) is None
    finally:
        approvals.FRESH.reset(token)


def test_no_pass_names_only_the_steps_with_neither_a_pass_nor_a_skip(
    picked: dict[str, Any],
) -> None:
    head = picked["commit"]({"docs/readme.md": "# no pass\n"})
    assert approvals.main(["local-ci", "--record", "--step", "build"]) == 0
    said = approvals.no_pass(head)
    assert "step `lint`" in said and "step `build`" not in said


def test_check_merge_lists_each_step_land_needs_and_which_has_no_record(
    picked: dict[str, Any],
) -> None:
    """#3745's second ask (#3750): check merge reads the steps as land does (gate_record) and says each one."""
    head = picked["commit"]({"docs/readme.md": "# merge\n"})
    pr = {**pull(), "number": 7, "headRefOid": head}
    loop = approvals.project()[1]
    assert approvals.main(["local-ci", "--record", "--step", "build"]) == 0
    lines = approvals.gate_step_records(pr, loop)
    assert len(lines) == 2 and all(line.startswith("PR #7: land's gate steps: ") for line in lines)
    assert f"no record of `{picked['commands']['lint']}`" in lines[0]
    assert "not selected:" in lines[1]
    assert approvals.main(["local-ci", "--record", "--step", "lint"]) == 0
    lines = approvals.gate_step_records(pr, loop)
    assert "recorded:" in lines[0] and "not selected:" in lines[1]
    assert HEAD_RECORDED(pr)
    # a policy with no `gate_steps` says nothing
    assert (
        approvals.gate_step_records(pr, approvals.Policy(gatekeeper_md("loop:\n  gate: echo ok\n")))
        == []
    )


def test_gate_record_and_land_ask_select_when_no_record_exists(
    picked: dict[str, Any], refs: dict[str, dict[str, Any]], capsys: pytest.CaptureFixture[str]
) -> None:
    """#4099: with neither a pass nor a skip record, gate-record (and so land and check merge) asks the step's
    `select` against `skip_base` from the base worktree; exit 10 counts the step as not needed."""
    head = picked["commit"]({"docs/readme.md": "# no build record\n"})
    assert approvals.main(["local-ci", "--record", "--step", "lint"]) == 0
    assert list(refs) and all(one["command"] == picked["commands"]["lint"] for one in refs.values())
    assert picked["asked"]() == []
    capsys.readouterr()
    assert approvals.main(["gate-record", head]) == 0
    out = capsys.readouterr().out
    assert "recorded: " in out
    assert f"not selected: `{picked['commands']['build']}`" in out
    assert "skip record" not in out
    # read-only: no skip record was written or published
    assert all(one["command"] == picked["commands"]["lint"] for one in refs.values())
    # the selector ran from the base worktree, never the head
    [[base, asked_head, cwd, step]] = picked["asked"]()
    assert (base, asked_head, step) == (picked["base"], head, "build")
    assert Path(cwd) != picked["repo"]
    # one rule for land (head_recorded) and check merge (gate_step_records)
    pr = {**pull(), "number": 9, "headRefOid": head}
    assert HEAD_RECORDED(pr)
    lines = approvals.gate_step_records(pr, approvals.project()[1])
    assert len(lines) == 2 and "recorded:" in lines[0] and "not selected:" in lines[1]


def test_gate_record_keeps_refusal_when_select_picks_fails_unkeyed_or_no_base(
    picked: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    """#4099: a picked head, a non-10 selector exit, a head that rewrites its selector, an unkeyed step, or no skip
    base keeps the refusal (exit 1)."""
    # 1. Head the selector picks (exit 0), with no record
    picked_head = picked["commit"]({"app/main.py": "value = 10\n"})
    capsys.readouterr()
    assert (
        approvals.main(["gate-record", picked_head, "--", *picked["commands"]["build"].split()])
        == 1
    )
    assert f"no record of `{picked['commands']['build']}`" in capsys.readouterr().out
    assert not HEAD_RECORDED({**pull(), "number": 10, "headRefOid": picked_head})
    # 2. Head that rewrites its selector to exit 10 while changing app/: base's selector runs, still exit 1
    tampered = picked["commit"](
        {"tools/select.py": "import sys\nsys.exit(10)\n", "app/main.py": "value = 11\n"}
    )
    assert (
        approvals.main(["gate-record", tampered, "--", *picked["commands"]["build"].split()]) == 1
    )
    # 3. Docs-only head with no skip_base: refusal kept without asking selector
    picked["base"] = picked["bases"]["base"] = picked["commit"]({"docs/readme.md": "# reset\n"})
    docs_head = picked["commit"]({"docs/readme.md": "# docs only\n"})
    asked_before = len(picked["asked"]())
    picked["bases"]["base"] = None
    assert (
        approvals.main(["gate-record", docs_head, "--", *picked["commands"]["build"].split()]) == 1
    )
    assert len(picked["asked"]()) == asked_before
    picked["bases"]["base"] = picked["base"]
    # 4. Unkeyed step on a docs-only head with no record: refusal kept without asking selector
    text = policy(picked["commands"], picked["select"], extra='select:\n  unkeyed: ["build"]\n')
    (picked["repo"] / POLICY).write_text(text)
    assert (
        approvals.main(["gate-record", docs_head, "--", *picked["commands"]["build"].split()]) == 1
    )
    assert len(picked["asked"]()) == asked_before
    # 5. Selector exiting with another code (exit 3) on a docs-only head with no record: refusal kept
    err_policy = policy(picked["commands"], f"{sys.executable} -c 'import sys; sys.exit(3)'")
    (picked["repo"] / POLICY).write_text(err_policy)
    assert (
        approvals.main(["gate-record", docs_head, "--", *picked["commands"]["build"].split()]) == 1
    )


def test_gate_record_asks_select_for_paths_keyed_step_with_no_record(
    picked: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    """#4099: a step with both `paths` (inputs_key) and `select` also asks its selector when no record exists."""
    text = policy(picked["commands"], picked["select"], extra="      paths: [app/**]\n")
    picked["base"] = picked["bases"]["base"] = picked["commit"]({POLICY: text})
    head = picked["commit"]({"docs/readme.md": "# paths no record\n"})
    capsys.readouterr()
    assert approvals.main(["gate-record", head, "--", *picked["commands"]["build"].split()]) == 0
    assert f"not selected: `{picked['commands']['build']}`" in capsys.readouterr().out
    assert len(picked["asked"]()) == 1
