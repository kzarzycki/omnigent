""".gatekeeper.yml's `checks:` section (#4039): the repo's check commands, read by one loader (gatekeeper.py's
check_setting) under the settings keys each reader always read. A key set there reaches each reader, an unknown or
misspelt key or a wrong type is refused naming the key, and a check left under `loop:` is refused naming its new place."""

from __future__ import annotations

import subprocess
import sys
from fractions import Fraction
from pathlib import Path

import pytest
from approvals_harness import approvals
from test_acceptance import ACCEPTANCE, check, repo  # noqa: F401
from test_approvals import put_policy
from test_approvals_acceptance_evidence import LOOP as POLICY_LOOP
from test_approvals_acceptance_evidence import acceptance_lines, briefing  # noqa: F401


def checks(body: str) -> approvals.Policy:
    """A .gatekeeper.yml whose `checks:` section holds `body`, keys flush left."""
    return approvals.Policy("checks:\n" + "".join(f"  {line}\n" for line in body.splitlines()))


def refused(text: str, key: str) -> str:
    """The refusal reading `key` of `text` gives; it names the key."""
    with pytest.raises(approvals.Refused) as caught:
        approvals.check_setting(text, key)
    return str(caught.value)


def test_affected_is_the_command_narrowing_reads() -> None:
    text = checks("affected: mise run check-affected")
    assert approvals.check_setting(text, "affected_tests") == "mise run check-affected"
    assert approvals.narrowing(text) == "mise run check-affected"
    assert approvals.narrowing(approvals.Policy("")) is None  # no `checks.affected`: the full gate


def test_report_is_the_path_the_rerun_counts_tests_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    text = checks("report: .qualify/junit.xml")
    assert approvals.check_setting(text, "test_report") == ".qualify/junit.xml"
    seen: list[str] = []
    monkeypatch.setattr(approvals, "toplevel", lambda: tmp_path)
    monkeypatch.setattr(
        approvals, "affected_tests", lambda base, text=None, exact=False: seen.append(text) or 0
    )
    report = tmp_path / ".qualify" / "junit.xml"
    report.parent.mkdir()
    report.write_text("<testsuite/>")
    approvals.rerun("abc", "base", text, False)
    assert (
        seen == [text] and not report.exists()
    )  # the rerun removed the report `checks.report` names


def test_gate_base_names_the_variable_the_selection_reads() -> None:
    assert approvals.gate_base_variable(checks("gate_base: LOOP_BASE")) == "LOOP_BASE"
    assert approvals.gate_base_variable(approvals.Policy("")) == "GATE_BASE"
    assert "checks.gate_base" in refused(checks("gate_base: not-a-name"), "gate_base")


def test_gate_base_is_the_variable_a_plain_gate_clears(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    put_policy(tmp_path, checks("gate_base: LOOP_BASE"))
    monkeypatch.setattr(approvals, "toplevel", lambda: tmp_path)
    monkeypatch.setattr(approvals, "local_ci_env", list)
    monkeypatch.setenv("LOOP_BASE", "abc")
    assert "LOOP_BASE" not in approvals.gate_env({"sets": {}})


def checkout_with(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    (tmp_path / ".git").mkdir(exist_ok=True)
    put_policy(tmp_path, text)
    monkeypatch.chdir(tmp_path)


def test_cost_sets_what_the_host_slot_count_follows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checkout_with(tmp_path, monkeypatch, checks("cost: {cores: 4, gb: 8, reserve_gb: 2}"))
    assert approvals.gate_cost() == ((Fraction(4), Fraction(8)), Fraction(2))
    checkout_with(tmp_path, monkeypatch, checks("cost: {cores: 2.5, gb: 6}"))
    assert approvals.gate_cost() == ((Fraction(5, 2), Fraction(6)), None)
    checkout_with(tmp_path, monkeypatch, checks("cost: {cores: 0, gb: 6}"))
    with pytest.raises(approvals.Refused, match="checks.cost"):
        approvals.gate_cost()


def test_wall_clock_variable_names_the_variable_drift_is_checked_in(tmp_path: Path) -> None:
    (tmp_path / "mise.toml").write_text('[env]\nSELECT_SECONDS = "1800"\n')
    drift = approvals.limit_drift(tmp_path, checks("wall_clock_variable: SELECT_SECONDS"))
    assert any("mise.toml: `SELECT_SECONDS` is 1800 seconds" in line for line in drift)


def test_acceptance_tests_is_the_command_the_brief_names() -> None:
    text = checks("acceptance: {tests: mise run acceptance --}")
    assert approvals.check_setting(text, "acceptance.tests") == "mise run acceptance --"
    assert approvals.check_setting(approvals.Policy(""), "acceptance.tests") is None


def test_acceptance_tests_is_the_command_brief_prints_for_each_spec(
    briefing: dict[str, object],
    capsys: pytest.CaptureFixture[str],
) -> None:
    briefing["loop"] = POLICY_LOOP + "\n" + checks("acceptance: {tests: mise run acceptance}")
    briefing["body"] = "Closes #12.\n\nSpec deviations: none\n"
    assert approvals.main(["brief", "7"]) == 0
    assert acceptance_lines(capsys) == ["- Acceptance tests: mise run acceptance 12"]


def run_acceptance(
    repo: Path, policy: str, script: str = "#!/bin/sh\nexit 0\n"
) -> subprocess.CompletedProcess[str]:
    (repo / ".gatekeeper.yml").write_text(policy)
    check(repo, "acceptance/7/check.sh", script)
    return subprocess.run(
        [sys.executable, str(ACCEPTANCE), "7"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )


def test_acceptance_budget_is_the_runners_budget(repo: Path) -> None:
    result = run_acceptance(repo, checks("acceptance: {budget: {spec: 0, nightly: 90}}"))
    assert result.returncode == 0, result
    assert "> 0 min, the spec budget" in result.stdout


def test_a_budget_off_its_schema_stops_the_acceptance_runner_naming_the_key_and_runs_no_check(
    repo: Path,
) -> None:
    marker = repo / "ran"
    result = run_acceptance(
        repo,
        checks("acceptance: {budget: {spec: soon, nightly: 90}}"),
        f"#!/bin/sh\ntouch {marker}\nexit 0\n",
    )
    assert result.returncode != 0 and "checks.acceptance.budget.spec" in result.stderr
    assert "PASS" not in result.stdout and not marker.exists()


@pytest.mark.parametrize(
    ("body", "named"),
    [
        ("afected: mise run check-affected", "afected"),
        ("affected: mise run x\nreprot: x.xml", "reprot"),
        ("cost: {cores: 1, gb: 1, reserve: 1}", "reserve"),
    ],
)
def test_a_misspelt_key_is_refused_naming_it(body: str, named: str) -> None:
    assert named in refused(checks(body), "affected_tests")


@pytest.mark.parametrize(
    ("body", "named"),
    [
        ("affected: [mise, run]", "checks.affected"),
        ("machine_exit: seventy", "checks.machine_exit"),
        ("required: lint", "checks.required"),
        ("cost: {cores: many, gb: 1}", "checks.cost.cores"),
        ("steps: [{name: a}]", "checks.steps"),
    ],
)
def test_a_wrong_type_is_refused_naming_the_key(body: str, named: str) -> None:
    assert named in refused(checks(body), "affected_tests")


def test_a_key_set_twice_is_refused() -> None:
    assert "set twice" in refused(checks("report: a.xml\nreport: b.xml"), "test_report")


@pytest.mark.parametrize(
    ("key", "moved"),
    [
        ("gate", "gate"),
        ("gate_steps", "steps"),
        ("machine_exit", "machine_exit"),
        ("required_checks", "required"),
    ],
)
def test_a_check_left_under_loop_is_refused_naming_its_checks_key(key: str, moved: str) -> None:
    text = approvals.Policy(f"loop:\n  {key}: x\n")
    assert f"`checks.{moved}`" in refused(text, "gate")


def test_the_checks_read_flat_under_the_keys_every_reader_reads() -> None:
    found = approvals.settings(
        checks(
            "gate: mise run check-fast\nmachine_exit: 78\nrequired: [lint]\naffected: mise run a\n"
            "report: r.xml\nsteps:\n  - {name: lint, command: mise run lint, where: any}"
        )
    )
    assert (found["gate"], found["machine_exit"], found["required_checks"]) == (
        "mise run check-fast",
        78,
        ["lint"],
    )
    assert (found["affected_tests"], found["test_report"]) == ("mise run a", "r.xml")
    assert [step["name"] for step in found["gate_steps"]] == ["lint"]
