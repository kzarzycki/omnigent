""".gatekeeper.yml (#4039): the repo's policy, pure YAML at its root, read from `origin/<base>` and never from the working
tree, so a PR can't weaken its own gate; the PR that adds the file (the base has none yet) runs its own checks on
`local-ci` and `affected-tests` alone. Its `checks:` and `tracker:` sections are what the gate's commands and the
tracker scripts (labels.py, board.py, issue.py) read, and `loop_config.py check` validates it with the loop config."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "gatekeeper" / "skills" / "gatekeeper" / "scripts"
TRACKER_SCRIPTS = ROOT / "github" / "skills" / "github-tracker" / "scripts"
LOOP_CONFIG = ROOT / "omnigent" / "skills" / "omnigent-agents" / "scripts" / "loop_config.py"


def load(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


sys.path.insert(
    0, str(SCRIPTS)
)  # the tracker scripts import the gatekeeper beside them, as when run
gk = load("gatekeeper_yml_gatekeeper", SCRIPTS / "gatekeeper.py")
labels = load("gatekeeper_yml_labels", TRACKER_SCRIPTS / "labels.py")
board = load("gatekeeper_yml_board", TRACKER_SCRIPTS / "board.py")
issue_cli = load("gatekeeper_yml_issue", TRACKER_SCRIPTS / "issue.py")
issue_forms = load("gatekeeper_yml_issue_forms", TRACKER_SCRIPTS / "issue_forms.py")
loop_config = load("gatekeeper_yml_loop_config", LOOP_CONFIG)

STRICT = """\
checks:
  gate: echo strict-gate
  affected: echo strict-affected
risk:
  paths:
    - .gatekeeper.yml
tracker:
  components:
    api: the HTTP service.
  board:
    Done: Closed
"""
# what a PR would like its own gate to be: no risk rule, a gate that checks nothing
WEAK = """\
checks:
  gate: "true"
"""


def git(where: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(where), *args], check=True, capture_output=True, text=True
    ).stdout


@pytest.fixture(autouse=True)
def fresh(monkeypatch: pytest.MonkeyPatch) -> None:
    """No policy line said yet and no working-tree override, whatever ran before."""
    monkeypatch.delenv(gk.WORKING_TREE_POLICY, raising=False)
    for cached in (gk.default_base, gk.unbased, gk.differs, gk.bootstrapped, gk.policy_ref):
        if clear := getattr(cached, "cache_clear", None):
            clear()


@pytest.fixture
def clone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A clone of an origin whose main holds app.py alone, on a PR branch `feature`; the test commits what main holds."""
    origin, repo = tmp_path / "origin.git", tmp_path / "repo"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    for key, value in (
        ("user.email", "loop@example.com"),
        ("user.name", "loop"),
        ("commit.gpgsign", "false"),
    ):
        git(repo, "config", key, value)
    git(repo, "remote", "add", "origin", str(origin))
    (repo / "app.py").write_text("value = 1\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "base")
    git(repo, "push", "-q", "origin", "main")
    git(repo, "fetch", "-q", "origin")
    git(repo, "remote", "set-head", "origin", "main")
    monkeypatch.chdir(repo)
    return repo


def on_main(repo: Path, text: str) -> None:
    """Commit `text` as main's .gatekeeper.yml and push it, as a landed policy change would."""
    (repo / ".gatekeeper.yml").write_text(text)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "policy")
    git(repo, "push", "-q", "origin", "main")
    git(repo, "fetch", "-q", "origin")


def on_branch(repo: Path, text: str) -> None:
    """A PR branch off main that rewrites .gatekeeper.yml to `text`, committed."""
    git(repo, "switch", "-qc", "feature")
    (repo / ".gatekeeper.yml").write_text(text)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "weaken the gate")


# --- read from origin/<base> ------------------------------------------------------------------------------------------


def test_the_policy_is_origins_and_a_pr_editing_it_cannot_weaken_its_own_gate(
    clone: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    on_main(clone, STRICT)
    on_branch(clone, WEAK)
    _, policy = gk.project()
    assert policy == STRICT  # the base's file, not the branch's
    assert gk.gate()[0] == "echo strict-gate"
    assert gk.narrowing() == "echo strict-affected"
    assert "differs from origin/main's" in capsys.readouterr().err
    # the edit to the policy itself is a risk path of the base's policy: the PR rates high
    assert gk.matches(gk.settings(policy)["risk"], set(), [".gatekeeper.yml"])


def test_a_pr_editing_the_policy_in_its_working_tree_alone_is_judged_by_origins(
    clone: Path,
) -> None:
    on_main(clone, STRICT)
    (clone / ".gatekeeper.yml").write_text(WEAK)  # not even committed
    assert gk.project()[1] == STRICT
    with (
        gk.bootstrap()
    ):  # local-ci and affected-tests too: the base has the file, so its checks are the bar
        assert gk.project()[1] == STRICT


def test_the_pr_that_adds_the_file_runs_its_own_checks_on_local_ci_and_affected_tests_alone(
    clone: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    on_branch(clone, STRICT)  # main has no .gatekeeper.yml yet
    assert gk.project() == (None, None)  # a merge-judging read: the base's policy, which is none
    with gk.bootstrap():
        tracker, policy = gk.project()
    assert policy == STRICT and tracker == STRICT
    assert capsys.readouterr().err.count("origin/main has no .gatekeeper.yml yet") == 1


def test_affected_tests_reads_the_bootstrap_file_and_resets_after(
    clone: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    on_branch(clone, STRICT)
    seen: list[str | None] = []
    monkeypatch.setattr(gk, "affected_tests", lambda *_a, **_k: seen.append(gk.project()[1]) or 0)
    monkeypatch.setattr(gk, "pack_behind", lambda _path: None)
    assert gk.main(["affected-tests"]) == 0
    assert seen == [STRICT]
    assert not gk.BOOTSTRAP.get()  # set for that verb alone, and reset after it
    assert gk.project()[1] is None


def test_local_ci_record_runs_the_gate_the_bootstrap_file_names(
    clone: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The real `local-ci --record` on the PR that adds the file: its gate is the file's `checks.gate` (`echo
    strict-gate`), which ran and passed, said once."""
    on_branch(clone, STRICT)
    monkeypatch.setattr(gk, "pack_behind", lambda _path: None)
    assert gk.main(["local-ci", "--record"]) == 0
    out, err = capsys.readouterr()
    assert "strict-gate" in out and "Local check passed" in out
    assert err.count("origin/main has no .gatekeeper.yml yet") == 1


def test_a_merge_check_never_reads_the_bootstrap_file(
    clone: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Outside local-ci and affected-tests the base's policy stands: none, so a merge check judges by the defaults and
    never by the rules the PR brings."""
    on_branch(clone, STRICT)
    for verb in ("check", "land"):
        assert verb not in gk.BOOTSTRAPPING
    assert gk.project() == (None, None)


def test_a_policy_without_a_tracker_section_has_no_tracker(clone: Path) -> None:
    """The tracker is the policy file only where it holds `tracker:`: without one, no label shape is checked, as with no
    tracker file before."""
    untracked = STRICT[: STRICT.index("tracker:")]
    on_main(clone, untracked)
    assert gk.project() == (None, untracked)
    on_main(clone, STRICT)
    assert gk.project() == (STRICT, STRICT)


def test_gate_env_and_gate_cost_read_the_bases_checks_not_the_prs(
    clone: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A PR that drops `checks.gate_base` and shrinks `checks.cost` in its own copy changes neither: the gate still clears
    the base's variable (so no narrowing base rides on a full pass) and the host slot is the base's size."""
    on_main(clone, "checks:\n  gate_base: BASE_GATE_VAR\n  cost: {cores: 4, gb: 8}\n")
    on_branch(clone, "checks:\n  cost: {cores: 1, gb: 1}\n")
    monkeypatch.setenv("BASE_GATE_VAR", "abc123")
    monkeypatch.setattr(gk, "local_ci_env", list)
    assert "BASE_GATE_VAR" not in gk.gate_env({"sets": {}})
    assert (
        gk.gate_env({"sets": {"BASE_GATE_VAR": "own"}})["BASE_GATE_VAR"] == "own"
    )  # a step's own setting stays
    assert gk.gate_cost() == ((4, 8), None)
    with gk.bootstrap():  # the base has the file, so local-ci reads the base's too
        assert gk.gate_cost() == ((4, 8), None)


def test_gate_cost_outside_a_checkout_is_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    assert gk.gate_cost() == (None, None)


def test_no_origin_ref_reads_the_working_tree_and_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    (repo / ".gatekeeper.yml").write_text(STRICT)
    monkeypatch.chdir(repo)
    assert gk.project()[1] == STRICT
    assert (
        "no origin/<base> ref, so the policy is read from the working tree"
        in capsys.readouterr().err
    )


# --- the sections --------------------------------------------------------------------------------------------------


def test_checks_and_tracker_load_and_the_policy_is_pure_yaml_12() -> None:
    found = gk.settings(gk.Policy(STRICT + "issue_lint:\n  mode: warn\n"))
    assert (found["gate"], found["affected_tests"]) == ("echo strict-gate", "echo strict-affected")
    assert found["tracker"]["board"] == {"Done": "Closed"}
    assert gk.label_names(STRICT)["component"] == {"area:api"}
    assert gk.issue_lint_settings(gk.Policy("issue_lint:\n  mode: enforce\n"))["mode"] == "enforce"
    # YAML 1.2: `yes` is a string, never a boolean read as one
    with pytest.raises(gk.Refused, match="risk.verifier"):
        gk.settings(gk.Policy("risk:\n  verifier: yes\n"))
    with pytest.raises(gk.Refused, match="not YAML"):
        gk.settings(gk.Policy("checks: [\n"))


def test_a_markdown_policy_is_no_policy_file() -> None:
    markdown = "# Gatekeeper\n\nThe policy.\n\n## Policy\n\n```yaml\nspec:\n  auto: true\n```\n"
    with pytest.raises(gk.Refused, match=r"\.gatekeeper\.yml is not YAML"):
        gk.settings(gk.Policy(markdown))


def test_this_repos_policy_protects_itself_and_the_loop_config_with_its_risk_paths() -> None:
    policy = gk.Policy((ROOT / ".gatekeeper.yml").read_text())
    paths = gk.settings(policy)["risk"]["paths"]
    for path in (
        ".gatekeeper.yml",
        ".agents/loop.yml",
        ".agents/loop.md",
        ".github/**",
        "CODEOWNERS",
    ):
        assert path in paths
    assert gk.matches(gk.settings(policy)["risk"], set(), [".gatekeeper.yml"])


# --- the tracker scripts read `tracker:` ---------------------------------------------------------------------------


def test_labels_board_and_issue_read_the_tracker_section(
    clone: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert "area:api" in labels.wanted(STRICT)
    assert board.mapping(STRICT) == {"Done": "Closed"}
    (clone / ".gatekeeper.yml").write_text(STRICT)
    monkeypatch.setattr(board, "toplevel", lambda: clone)
    assert board.mapping(board.tracker_file()) == {"Done": "Closed"}
    monkeypatch.setenv(gk.WORKING_TREE_POLICY, "1")
    tracker, _policy = issue_cli.context()
    assert tracker is not None and "area:api" in issue_cli.label_names(tracker)["component"]


def test_labels_sync_refuses_a_policy_without_a_tracker_section(
    clone: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A policy file that names no label (no `tracker:`) is no list to sync against: refused, never every unused label
    deleted."""
    monkeypatch.setattr(labels, "toplevel", lambda: clone)
    monkeypatch.setattr(labels, "existing", lambda: {"area:web": ("ededed", "the web UI")})
    (clone / ".gatekeeper.yml").write_text(WEAK)
    with pytest.raises(labels.Refused, match=r"has no `tracker:` section"):
        labels.sync(dry_run=True)


FORM = """name: Bug
body:
  - type: dropdown
    id: category
    attributes:
      label: Category
      options:
        - kind:bug
"""


def test_issue_forms_list_no_option_from_a_policy_without_a_tracker_section(
    clone: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Without `tracker:` every managed dropdown is refused, as without a tracker file, and no form is written."""
    form = clone / ".github" / "ISSUE_TEMPLATE" / "bug.yml"
    form.parent.mkdir(parents=True)
    form.write_text(FORM)
    (clone / ".gatekeeper.yml").write_text(WEAK)
    assert issue_forms.run(clone, sync=True) == 1
    assert "the category dropdown has nothing to list" in capsys.readouterr().out
    assert form.read_text() == FORM


def test_labels_sync_reads_the_policy_file_and_refuses_without_one(
    clone: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(labels, "toplevel", lambda: clone)
    monkeypatch.setattr(labels, "existing", dict)
    with pytest.raises(labels.Refused, match=r"no \.gatekeeper\.yml"):
        labels.sync(dry_run=True)
    (clone / ".gatekeeper.yml").write_text(STRICT)
    assert labels.sync(dry_run=True) == 0
    assert "would create area:api" in capsys.readouterr().out


# --- loop_config.py check -------------------------------------------------------------------------------------------


def run_check(repo: Path, home: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(LOOP_CONFIG), "check", "--repo", str(repo)],
        capture_output=True,
        text=True,
        check=False,
        env={"PATH": "/usr/bin:/bin:" + str(Path(sys.executable).parent), "HOME": str(home)},
    )


def test_hook_and_check_loop_config_check_passes_this_repos_policy_and_loop_config(
    tmp_path: Path,
) -> None:
    done = run_check(ROOT, tmp_path)
    assert done.returncode == 0, done.stderr
    assert ".gatekeeper.yml" in done.stdout and ".agents/loop.yml" in done.stdout


@pytest.mark.parametrize(
    ("policy", "loop", "named"),
    [
        ("checks:\n  gaet: x\n", "", "checks.gaet: unknown key (did you mean gate?)"),
        (
            "checks:\n  machine_exit: seventy\n",
            "",
            "checks.machine_exit: 'seventy' is not a whole number",
        ),
        ("risk:\n  verifier: yes\n", "", "risk.verifier: 'yes' is not true or false"),
        ("agents:\n  lead: {}\n", "", "agents is an operational key"),
        ("polcy: {}\n", "", "polcy: unknown key"),
        ("", "checks:\n  gate: x\n", "checks is a repo policy key"),
        ("", "cloud:\n  wroker: none\n", "cloud.wroker: unknown key"),
        ("checks: [\n", "", "not YAML"),
    ],
)
def test_hook_and_check_loop_config_check_refuses_an_invalid_key_naming_file_and_key(
    tmp_path: Path, policy: str, loop: str, named: str
) -> None:
    repo, home = tmp_path / "repo", tmp_path / "home"
    (repo / ".agents").mkdir(parents=True)
    home.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    if policy:
        (repo / ".gatekeeper.yml").write_text(policy)
    if loop:
        (repo / ".agents" / "loop.yml").write_text(loop)
    done = run_check(repo, home)
    assert done.returncode == 1
    assert named in done.stderr
    assert (".gatekeeper.yml" if policy else "loop.yml") in done.stderr


@pytest.mark.parametrize(
    ("policy", "named"),
    [
        (
            "spec:\n  auto: [bugs]\n",
            "spec.auto: ['bugs'] is not true, false or a list of spec kinds",
        ),
        (
            "levels:\n  high:\n    merge: owners\n",
            "levels.high.merge: 'owners' is not one of gates, go, approval",
        ),
        (
            "levels:\n  high:\n    spec: gates\n",
            "levels.high.spec: 'gates' is not one of policy, approval",
        ),
        ("checks:\n  cost: {cores: 2}\n", "checks.cost: lacks gb"),
        ("checks:\n  steps:\n    - {name: a, command: x}\n", "checks.steps[0]: lacks where"),
        ("bot:\n  dep:\n    branch: deps/\n", "bot.dep: lacks paths"),
        (
            "bot:\n  dep:\n    paths: [uv.lock]\n    waive: [verifier]\n",
            "bot.dep.waive names verifier; it may name issue, evidence",
        ),
        ("checks:\n  gate: a\n  gate: b\n", "'gate' is set twice"),
    ],
    ids=[
        "spec-kind",
        "merge-action",
        "spec-action",
        "cost-no-gb",
        "step-no-where",
        "bot-no-paths",
        "bot-bad-waive",
        "twice",
    ],
)
def test_hook_and_check_the_pre_commit_check_refuses_what_the_gatekeeper_refuses(
    tmp_path: Path, policy: str, named: str
) -> None:
    """A policy `loop_config.py check` lets through would reach the base and be refused there by every loop step: each
    of these fails the pre-commit check, naming the file and key, as the gatekeeper's loader refuses it."""
    repo, home = tmp_path / "repo", tmp_path / "home"
    repo.mkdir()
    home.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / ".gatekeeper.yml").write_text(policy)
    done = run_check(repo, home)
    assert done.returncode == 1 and named in done.stderr and ".gatekeeper.yml" in done.stderr, (
        done.stderr
    )
    with pytest.raises(gk.Refused):
        gk.settings(gk.Policy(policy))


def test_hook_and_check_pre_commit_runs_loop_config_check_on_both_files() -> None:
    """pre-commit runs `lint:loop-config` when `.gatekeeper.yml` or the loop config changes, and the mise task it calls
    (so `mise run check:lint` runs it too) is `loop_config.py check` on the whole repo."""
    import re
    import tomllib

    import yaml

    hooks = [
        hook
        for repo in yaml.safe_load((ROOT / ".pre-commit-config.yaml").read_text())["repos"]
        for hook in repo["hooks"]
    ]
    [hook] = [hook for hook in hooks if hook["id"] == "lint:loop-config"]
    assert hook["entry"] == "mise run lint:loop-config" and hook["pass_filenames"] is False
    assert hook.get("stages", ["pre-commit"]) == ["pre-commit"]
    files = re.compile(hook["files"])
    for path in (".gatekeeper.yml", ".agents/loop.yml", ".agents/loop.local.yml"):
        assert files.search(path), path
    for path in ("docs/gatekeeper.yml", ".agents/loop.md", "x.gatekeeper.yml", ".mergify.yml"):
        assert not files.search(path), path
    tasks = tomllib.loads((ROOT / ".mise" / "conf.d" / "loop.toml").read_text())["tasks"]
    run = tasks["lint:loop-config"]["run"]
    assert "omnigent/skills/omnigent-agents/scripts/loop_config.py check" in run


def test_load_gatekeeper_reads_origins_file_never_the_working_trees(clone: Path) -> None:
    on_main(clone, STRICT)
    (clone / ".gatekeeper.yml").write_text(WEAK)
    data, where = loop_config.load_gatekeeper(clone)
    assert where == "origin/main:.gatekeeper.yml" and data["checks"]["gate"] == "echo strict-gate"
    data, where = loop_config.load_gatekeeper(clone, working_tree=True)
    assert data["checks"]["gate"] == "true" and where.endswith(".gatekeeper.yml")
    # a newer key on main never stops an older pack's read; a strict check refuses it
    on_main(clone, STRICT + "newer:\n  key: 1\n")
    assert loop_config.load_gatekeeper(clone)[0]["checks"]["gate"] == "echo strict-gate"
    with pytest.raises(loop_config.ConfigError, match="newer: unknown key"):
        loop_config.load_gatekeeper(clone, strict=True)


def test_the_two_schemas_name_the_same_keys() -> None:
    """loop_config.py's GATEKEEPER_SCHEMA (the pre-commit check) and gatekeeper.py's SCHEMA (the loader) hold the same
    sections and keys, so a key the gatekeeper reads is never refused on commit, and none it doesn't read passes."""
    ours = loop_config.GATEKEEPER_SCHEMA
    theirs = {**gk.SCHEMA, "bot": gk.SCHEMA["bot"], "tracker": dict.fromkeys(gk.TRACKED)}
    assert set(ours) == set(theirs)
    for name, section in theirs.items():
        if name == "bot":  # a map of logins, each holding these keys
            assert set(ours[name][2]) == set(section)
        else:
            assert set(ours[name]) == set(section), name
