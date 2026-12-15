"""issue_lint at the gate's transitions (#3929): `approve spec` and `check build` (a PR's linked issues, and an issue
before its PR) under `issue_lint.mode` off, warn and enforce, read from the base's policy, with `since` grandfathering
and the exemptions; and `check setup`'s read of the `issue_lint` section and of github-tracker's Issue Forms drift
check. The linter's own rules are test_issue_lint.py's; lint-issue's CLI is test_approvals_issue_lint.py's."""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from approvals_harness import (
    TRACKER,
    approvals,
    committed,
    gatekeeper_md,
    git_in,
    issue,
    note,
    pull,
    record,
)
from test_approvals import put_policy, put_tracker

GOOD = """## Problem

The importer drops rows.

## Solution

Keep them.

## Acceptance

### Before merge

- Rows survive an import. Check: `uv run pytest tests/test_import.py`

### After merge

none

## Out of Scope

- The exporter.
"""
# the same spec with no Out of Scope: one SPEC-001 error
BAD = GOOD.split("## Out of Scope")[0]
MISSING = "#1: issue_lint error SPEC-001: the spec lacks `## Out of Scope`"
RECHECK = (
    "#1: fix each issue_lint error in its spec, then `gatekeeper.py lint-issue 1` rechecks it"
    " (`issue_lint.mode: enforce`)"
)
LABELS = ("kind:bug", "area:web", "size:S")


def spec_issue(
    body: str = GOOD, *labels: str, created: str | None = "2026-12-01T00:00:00Z"
) -> dict[str, Any]:
    """Issue #1 holding `body` as its spec, approved by the owner (its record names that text), created at `created`."""
    found = issue(1, *LABELS, "approved:spec", *labels, body=body)
    found |= {"title": "Keep imported rows", "createdAt": created}
    found["comments"]["nodes"].append(note(record("spec", "owner", spec=approvals.texted(found))))
    return found


def policy(**lint: str) -> str:
    return "issue_lint:\n" + "".join(f"  {key}: {value}\n" for key, value in lint.items())


@pytest.fixture
def checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """A checkout whose tracker is the fixture's and whose .gatekeeper.yml a test writes (write), read from the working
    tree; issue #1 (state["issue"]) as the tracker port reads it, the PR (state["pull"]) closing it, and every write
    the gate makes (state["writes"])."""
    agents = tmp_path
    agents.mkdir(parents=True, exist_ok=True)
    put_tracker(agents, TRACKER)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(approvals.WORKING_TREE_POLICY, "1")
    state: dict[str, Any] = {"issue": spec_issue(), "writes": []}
    state["pull"] = pull(files=("app.py",))

    def write(settings: str) -> None:
        put_policy(agents, gatekeeper_md(settings))

    state["write"] = write
    write("")
    monkeypatch.setattr(approvals, "issue_node", lambda _n: state["issue"])
    monkeypatch.setattr(approvals, "pull_request", lambda _n: state["pull"])
    monkeypatch.setattr(approvals, "one_repo", lambda: None)
    monkeypatch.setattr(approvals, "repo_settings", lambda: {"private": True})
    monkeypatch.setattr(
        approvals, "comment", lambda n, body: state["writes"].append(("comment", n, body))
    )
    monkeypatch.setattr(
        approvals, "label", lambda n, name, add: state["writes"].append(("label", n, name, add))
    )
    monkeypatch.setattr(approvals, "minimize", lambda _id: None)
    monkeypatch.setattr(approvals, "current_pr", lambda: None)
    # the branch `check build --issue` judges: no files changed yet
    monkeypatch.setattr(
        approvals, "git", lambda *args: "" if args[0] == "diff" else "ref: refs/heads/main\tHEAD\n"
    )
    return state


def approve(capsys: pytest.CaptureFixture[str]) -> tuple[int, str, str]:
    code = approvals.main(["approve", "spec", "1"])
    out = capsys.readouterr()
    return code, out.out, out.err


def build(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, list[str], str]:
    code = approvals.main(["check", "build", *args])
    out = capsys.readouterr()
    return code, out.out.splitlines(), out.err


def lint_lines(err: str) -> list[str]:
    return [line for line in err.splitlines() if "issue_lint" in line]


# ---- approve spec


def test_approve_spec_under_mode_off_lints_nothing(checkout, capsys) -> None:
    checkout["issue"] = spec_issue(BAD)
    code, _out, err = approve(capsys)
    assert code == 0 and lint_lines(err) == []
    assert ("label", 1, "approved:spec", True) in checkout["writes"]


def test_approve_spec_under_warn_prints_each_finding_and_approves(checkout, capsys) -> None:
    checkout["write"](policy(mode="warn"))
    checkout["issue"] = spec_issue(BAD)
    code, _out, err = approve(capsys)
    assert code == 0 and lint_lines(err) == [MISSING]
    assert [w[0] for w in checkout["writes"]] == ["comment", "label", "label"]


def test_approve_spec_under_enforce_refuses_naming_each_rule_and_posts_nothing(
    checkout, capsys
) -> None:
    checkout["write"](policy(mode="enforce"))
    checkout["issue"] = spec_issue(BAD.replace("## Solution", "## Fix"))
    code, out, err = approve(capsys)
    assert code == 1 and checkout["writes"] == []
    said = out + err
    assert "approve spec #1: issue_lint refuses the spec, so nothing is posted" in said
    assert MISSING in said and "#1: issue_lint error SPEC-001: the spec lacks `## Solution`" in said
    assert RECHECK in said


def test_approve_spec_under_enforce_approves_a_clean_spec(checkout, capsys) -> None:
    checkout["write"](policy(mode="enforce"))
    code, _out, err = approve(capsys)
    assert code == 0 and lint_lines(err) == []
    assert ("label", 1, "approved:spec", True) in checkout["writes"]


def test_approve_spec_under_enforce_prints_a_warning_and_approves(checkout, capsys) -> None:
    checkout["write"](policy(mode="enforce"))
    one = "- Rows survive an import. Check: `uv run pytest tests/test_import.py`"
    same = "- One holds. Check: `mise run check-fast`\n- Two holds. Check: `mise run check-fast`"
    checkout["issue"] = spec_issue(GOOD.replace(one, same))
    code, _out, err = approve(capsys)
    assert code == 0 and [line.split(":")[1] for line in lint_lines(err)] == [
        " issue_lint warning SPEC-006"
    ]


@pytest.mark.parametrize(
    ("created", "grandfathered"),
    [
        ("2026-11-30T23:59:59Z", True),
        ("2026-12-01T00:00:00Z", False),
        (None, False),  # no date: linted, never grandfathered
        ("", False),
    ],
    ids=["before", "on-the-day", "missing", "empty"],
)
def test_approve_spec_grandfathers_an_issue_created_before_since(
    checkout, capsys, monkeypatch, created: str | None, grandfathered: bool
) -> None:
    checkout["write"](policy(mode="enforce", since='"2026-12-01"'))
    checkout["issue"] = spec_issue(BAD, created=created)
    if grandfathered:  # nothing is linted, so the forge is not asked whether the repo is public

        def unasked() -> dict[str, Any]:
            raise AssertionError("repo_settings")

        monkeypatch.setattr(approvals, "repo_settings", unasked)
    code, out, err = approve(capsys)
    if grandfathered:
        assert code == 0 and lint_lines(err) == [
            f"#1: issue_lint grandfathers it: created {created}, before `issue_lint.since` 2026-12-01"
        ]
    else:
        assert code == 1 and MISSING in out + err and checkout["writes"] == []


@pytest.mark.parametrize(
    ("value", "instant"),
    [
        ("2026-12-01", "2026-12-01T00:00:00+00:00"),
        ("20261201", "2026-12-01T00:00:00+00:00"),
        ("2026-12-01T00:00:00Z", "2026-12-01T00:00:00+00:00"),
        ("2026-12-01T02:00:00+02:00", "2026-12-01T00:00:00+00:00"),
        ("2026-11-30T19:00:00-05:00", "2026-12-01T00:00:00+00:00"),
        ("2026-12-01 12:00:00Z", "2026-12-01T12:00:00+00:00"),
        ("2026-12-01T12:00:00", "2026-12-01T12:00:00+00:00"),  # no offset: UTC
        ("yesterday", None),
        ("", None),
        (None, None),
    ],
)
def test_an_iso_date_or_time_is_read_as_an_instant_in_utc(value, instant) -> None:
    found = approvals.parse_iso_utc(value)
    assert (found.isoformat() if found else None) == instant


class OldIsoDatetime(datetime):
    """datetime as Python 3.9 parses ISO text, the gate verbs' floor: no trailing `Z` and no basic date."""

    @classmethod
    def fromisoformat(cls, text: str) -> datetime:
        if text[-1:] in ("Z", "z") or re.fullmatch(r"\d{8}", text):
            raise ValueError(f"Invalid isoformat string: {text!r}")
        return super().fromisoformat(text)


@pytest.mark.parametrize(
    ("value", "instant"),
    [
        ("20261201", "2026-12-01T00:00:00+00:00"),
        ("2026-12-01T00:00:00Z", "2026-12-01T00:00:00+00:00"),
        ("2026-12-01 12:00:00z", "2026-12-01T12:00:00+00:00"),
    ],
)
def test_a_z_or_basic_date_is_read_where_fromisoformat_refuses_it(
    monkeypatch, value, instant
) -> None:
    """Python 3.9's fromisoformat refuses `Z` and `20261201`; parse_iso_utc reads them itself, so a gate run there
    compares the same instants as check setup (3.11) validated."""
    monkeypatch.setattr(approvals, "datetime", OldIsoDatetime)
    found = approvals.parse_iso_utc(value)
    assert found is not None and found.isoformat() == instant


@pytest.mark.parametrize(
    ("since", "created", "grandfathered"),
    [
        # each pair compares the other way as text, so only the instants decide
        ("2026-12-01T02:00:00+02:00", "2026-12-01T01:00:00Z", False),
        ("2026-11-30T19:00:00-05:00", "2026-11-30T23:00:00Z", True),
        ("2026-12-01 12:00:00Z", "2026-12-01T11:00:00Z", True),
        ("20261201", "2026-12-08T00:00:00Z", False),
        ("yesterday", "2026-12-08T00:00:00Z", False),  # no date: grandfathers nothing
    ],
    ids=["offset-after", "offset-before", "space", "basic-date", "not-a-date"],
)
def test_since_grandfathers_by_instant_never_by_text(
    checkout, capsys, since: str, created: str, grandfathered: bool
) -> None:
    checkout["write"](policy(mode="enforce", since=f'"{since}"'))
    checkout["issue"] = spec_issue(BAD, created=created)
    code, out, err = approve(capsys)
    if grandfathered:
        assert code == 0 and lint_lines(err) == [
            f"#1: issue_lint grandfathers it: created {created}, before `issue_lint.since` {since}"
        ]
    else:
        assert code == 1 and MISSING in out + err and checkout["writes"] == []


@pytest.mark.parametrize(
    ("lint", "labels"),
    [
        ({}, ("wayfinder:decision",)),
        ({"exempt_kinds": "[bug]"}, ()),
        ({"exempt_labels": "[legacy]"}, ("legacy",)),
    ],
    ids=["wayfinder", "exempt-kind", "exempt-label"],
)
def test_approve_spec_lints_no_exempt_issue(checkout, capsys, lint: dict[str, str], labels) -> None:
    checkout["write"](policy(mode="enforce", **lint))
    checkout["issue"] = spec_issue(BAD, *labels)
    code, _out, err = approve(capsys)
    assert code == 0 and lint_lines(err) == []


def test_approve_spec_holds_an_epic_to_its_own_profile(checkout, capsys) -> None:
    checkout["write"](policy(mode="enforce"))
    epic = "## Problem\n\nRows drop.\n\n## Outcome\n\nThey stay.\n"
    found = issue(1, "kind:enhancement", "area:web", "epic", body=epic)
    checkout["issue"] = found | {"title": "Keep imported rows", "createdAt": "2026-12-01T00:00:00Z"}
    assert approve(capsys)[0] == 0
    checkout["issue"]["body"] = "## Outcome\n\nThey stay.\n"
    code, out, err = approve(capsys)
    assert (
        code == 1
        and "#1: issue_lint error SPEC-001: an epic needs a `## Problem` section" in out + err
    )


def test_approve_spec_checks_labels_against_the_trackers(checkout, capsys) -> None:
    checkout["write"](policy(mode="enforce"))
    checkout["issue"] = spec_issue(GOOD, "area:nowhere")
    code, out, err = approve(capsys)
    assert code == 1 and "#1: issue_lint error LBL-001" in out + err


def test_approving_a_plan_lints_nothing(checkout, capsys) -> None:
    checkout["write"](policy(mode="enforce"))
    checkout["issue"] = spec_issue(BAD)
    checkout["issue"]["comments"]["nodes"].append(note("## Plan\n\nDo it."))
    assert approvals.main(["approve", "plan", "1"]) == 0
    assert lint_lines(capsys.readouterr().err) == []


def test_withdrawing_a_spec_approval_lints_nothing(checkout, capsys) -> None:
    checkout["write"](policy(mode="enforce"))
    checkout["issue"] = spec_issue(BAD)
    assert approvals.main(["approve", "spec", "1", "--withdraw"]) == 0
    assert lint_lines(capsys.readouterr().err) == []


# ---- check build


@pytest.mark.parametrize("args", [("7",), ("--issue", "1")], ids=["pr", "issue"])
def test_check_build_under_mode_off_lints_nothing(checkout, capsys, args) -> None:
    checkout["pull"]["closingIssuesReferences"]["nodes"] = [spec_issue(BAD)]
    checkout["issue"] = spec_issue(BAD)
    code, _out, err = build(capsys, *args)
    assert code == 0 and lint_lines(err) == []


@pytest.mark.parametrize("args", [("7",), ("--issue", "1")], ids=["pr", "issue"])
def test_check_build_under_warn_prints_findings_and_passes(checkout, capsys, args) -> None:
    checkout["write"](policy(mode="warn"))
    checkout["pull"]["closingIssuesReferences"]["nodes"] = [spec_issue(BAD)]
    checkout["issue"] = spec_issue(BAD)
    code, out, err = build(capsys, *args)
    assert code == 0 and lint_lines(err) == [MISSING]
    assert MISSING not in out


@pytest.mark.parametrize("args", [("7",), ("--issue", "1")], ids=["pr", "issue"])
def test_check_build_under_enforce_refuses_on_each_error(checkout, capsys, args) -> None:
    checkout["write"](policy(mode="enforce"))
    checkout["pull"]["closingIssuesReferences"]["nodes"] = [spec_issue(BAD)]
    checkout["issue"] = spec_issue(BAD)
    code, out, _err = build(capsys, *args)
    assert code == 1 and out == [MISSING, RECHECK]


@pytest.mark.parametrize("args", [("7",), ("--issue", "1")], ids=["pr", "issue"])
def test_check_build_under_enforce_passes_a_clean_spec(checkout, capsys, args) -> None:
    checkout["write"](policy(mode="enforce"))
    checkout["pull"]["closingIssuesReferences"]["nodes"] = [spec_issue()]
    code, _out, err = build(capsys, *args)
    assert code == 0 and lint_lines(err) == []


@pytest.mark.parametrize("args", [("7",), ("--issue", "1")], ids=["pr", "issue"])
def test_check_build_grandfathers_an_issue_created_before_since(checkout, capsys, args) -> None:
    checkout["write"](policy(mode="enforce", since='"2026-12-01T00:00:00Z"'))
    old = spec_issue(BAD, created="2026-11-01T00:00:00Z")
    checkout["pull"]["closingIssuesReferences"]["nodes"] = [old]
    checkout["issue"] = old
    code, _out, err = build(capsys, *args)
    notice = (
        "#1: issue_lint grandfathers it: created 2026-11-01T00:00:00Z, before `issue_lint.since`"
        " 2026-12-01T00:00:00Z"
    )
    assert code == 0 and lint_lines(err) == [notice]
    undated = spec_issue(BAD, created=None) | {"lastEditedAt": "2026-12-02T00:00:00Z"}
    checkout["pull"]["closingIssuesReferences"]["nodes"] = [undated]
    checkout["issue"] = undated
    assert build(capsys, *args)[:2] == (1, [MISSING, RECHECK])


@pytest.mark.parametrize("args", [("7",), ("--issue", "1")], ids=["pr", "issue"])
def test_check_build_lints_no_exempt_issue(checkout, capsys, args) -> None:
    checkout["write"](policy(mode="enforce", exempt_labels="[legacy]"))
    exempt = spec_issue(BAD, "legacy")
    checkout["pull"]["closingIssuesReferences"]["nodes"] = [exempt]
    checkout["issue"] = exempt
    code, _out, err = build(capsys, *args)
    assert code == 0 and lint_lines(err) == []


def test_check_build_lints_a_spec_once_when_it_adopts_the_owners_label(checkout, capsys) -> None:
    """The owner's own `approved:spec` label, recorded by `check build` as their approval, is not linted again at the
    record: `check build` lints the spec itself."""
    checkout["write"](policy(mode="warn"))
    found = issue(1, *LABELS, "approved:spec", body=BAD)
    found |= {"title": "Keep imported rows", "createdAt": "2026-12-01T00:00:00Z"}
    found["timelineItems"] = {
        "nodes": [
            {
                "__typename": "LabeledEvent",
                "createdAt": "2026-12-02T00:00:00Z",
                "actor": {"__typename": "User", "login": "octocat"},
                "label": {"name": "approved:spec"},
            }
        ]
    }
    checkout["issue"] = found
    _code, out, err = build(capsys, "--issue", "1")
    assert out[0].startswith("#1: recorded the approver's `approved:spec`")
    assert lint_lines(err) == [MISSING]


@pytest.mark.slow  # a real git repo: init, commit and a remote-tracking ref
def test_check_build_reads_issue_lint_from_the_bases_policy(
    checkout, capsys, tmp_path, monkeypatch
) -> None:
    """A PR's own edit of .gatekeeper.yml never loosens its gate: `origin/main` says enforce, the working tree off."""
    repo = tmp_path / "repo"
    committed(repo)
    agents = repo
    agents.mkdir(parents=True, exist_ok=True)
    put_tracker(agents, TRACKER)
    put_policy(agents, gatekeeper_md(policy(mode="enforce")))
    git_in(repo, "add", "-A")
    git_in(repo, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "policy")
    git_in(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    put_policy(agents, gatekeeper_md(policy(mode="off")))
    monkeypatch.chdir(repo)
    monkeypatch.delenv(approvals.WORKING_TREE_POLICY)
    monkeypatch.setattr(approvals, "toplevel", lambda: repo)
    checkout["pull"]["closingIssuesReferences"]["nodes"] = [spec_issue(BAD)]
    code, out, err = build(capsys, "7")
    assert code == 1 and out == [MISSING, RECHECK]
    assert "differs from origin/main's" in err


# ---- check setup


@pytest.fixture
def setup_repo(checkout, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """`check setup` in the checkout, no GitHub setting read, and github-tracker installed at state["tracker"] (a
    folder whose scripts/ a test fills), or None for none."""
    monkeypatch.setattr(approvals, "toplevel", Path.cwd)
    monkeypatch.setattr(approvals, "repo_settings", dict)
    monkeypatch.setattr(approvals, "session_notice", lambda: ["notice"])
    folder = tmp_path / "github-tracker" / "scripts"
    folder.mkdir(parents=True)
    state: dict[str, Any] = {"checkout": checkout, "scripts": folder, "tracker": folder}
    monkeypatch.setattr(
        approvals,
        "installed_scripts",
        lambda skill: state["tracker"] if skill == "github-tracker" else None,
    )
    return state


def setup(capsys: pytest.CaptureFixture[str]) -> tuple[int, str]:
    code = approvals.main(["check", "setup"])
    return code, capsys.readouterr().out


def forms(state: dict[str, Any], exit_code: int, said: str = "", stderr: str = "") -> None:
    """issue_forms.py, as github-tracker would install it: its `--check` prints `said` and exits `exit_code`; it
    records its arguments and the directory it ran in."""
    (Path.cwd() / ".github" / "ISSUE_TEMPLATE").mkdir(parents=True, exist_ok=True)
    (state["scripts"] / "issue_forms.py").write_text(
        "import os, sys\n"
        "open(os.path.join(os.path.dirname(__file__), 'ran'), 'w').write(' '.join(sys.argv[1:]) + '|' + os.getcwd())\n"
        f"print({said!r})\n"
        f"sys.stderr.write({stderr!r})\n"
        f"sys.exit({exit_code})\n"
    )


def test_setup_passes_with_issue_lint_set_and_no_issue_forms(setup_repo, capsys) -> None:
    setup_repo["checkout"]["write"](policy(mode="enforce", since='"2026-12-01"'))
    code, out = setup(capsys)
    assert code == 0 and "issue_lint" not in out and "ISSUE_TEMPLATE" not in out


@pytest.mark.parametrize(
    ("since", "said"),
    [
        ('"yesterday"', "`issue_lint.since` is 'yesterday', no ISO 8601 date"),
        ("2026-12-01", "`issue_lint.since` must be a string"),
    ],
    ids=["not-a-date", "unquoted"],
)
def test_setup_refuses_an_issue_lint_since_it_cannot_compare(
    setup_repo, capsys, since, said
) -> None:
    setup_repo["checkout"]["write"](policy(mode="warn", since=since))
    code, out = setup(capsys)
    assert code == 1 and said in out


def test_setup_refuses_an_issue_lint_mode_off_its_schema(setup_repo, capsys) -> None:
    setup_repo["checkout"]["write"](policy(mode="strict"))
    code, out = setup(capsys)
    assert code == 1 and "issue_lint.mode" in out


@pytest.mark.slow  # spawns a Python for the stub issue_forms.py
def test_setup_runs_issue_forms_check_at_the_root_and_passes_in_sync(
    setup_repo, capsys, monkeypatch
) -> None:
    """Run from a subdirectory of the checkout, the forms check still runs at the repo's root."""
    root = Path.cwd()
    forms(setup_repo, 0, "in sync")
    (root / "src").mkdir()
    monkeypatch.setattr(approvals, "toplevel", lambda: root)
    monkeypatch.chdir(root / "src")
    code, out = setup(capsys)
    assert code == 0 and "ISSUE_TEMPLATE" not in out
    args, cwd = (setup_repo["scripts"] / "ran").read_text().split("|")
    assert args == "--check" and Path(cwd).resolve() == root.resolve()


@pytest.mark.slow  # spawns a Python for the stub issue_forms.py
def test_setup_reports_issue_forms_drift_said_on_stderr(setup_repo, capsys) -> None:
    """A forms check that says its drift on stderr alone is reported in its words, as one on stdout is."""
    forms(setup_repo, 1, stderr="feature.yml: the size dropdown lacks size:XS\n")
    code, out = setup(capsys)
    assert code == 1
    assert (
        "`issue_forms.py --check` exited 1: feature.yml: the size dropdown lacks size:XS): run"
        in out
    )


@pytest.mark.slow  # spawns a Python for the stub issue_forms.py
def test_setup_reports_issue_forms_drift_as_a_gap(setup_repo, capsys) -> None:
    forms(setup_repo, 1, "bug.yml: the area dropdown lacks area:web")
    code, out = setup(capsys)
    assert code == 1
    assert (
        ".github/ISSUE_TEMPLATE/ drifted from the policy (github-tracker's `issue_forms.py --check` exited 1:"
        " bug.yml: the area dropdown lacks area:web): run `issue_forms.py` to regenerate the forms"
    ) in out


def test_setup_runs_no_forms_check_for_another_tracker_adapter(
    setup_repo, capsys, monkeypatch
) -> None:
    monkeypatch.setitem(approvals.ADAPTERS, "other", approvals.github)
    setup_repo["checkout"]["write"]("adapters:\n  tracker: other\n")
    forms(setup_repo, 1, "drift")
    assert setup(capsys)[0] == 0 and not (setup_repo["scripts"] / "ran").exists()


def test_setup_reports_a_forms_check_that_cannot_run(setup_repo, capsys, monkeypatch) -> None:
    forms(setup_repo, 0)
    monkeypatch.setattr(approvals.sys, "executable", str(Path.cwd() / "no-python"))
    code, out = setup(capsys)
    assert code == 1 and "github-tracker's `issue_forms.py --check` could not run:" in out


@pytest.mark.parametrize("absent", ["template", "script", "skill"])
def test_setup_skips_the_forms_check_when_a_part_is_absent(setup_repo, capsys, absent) -> None:
    forms(setup_repo, 1, "drift")
    if absent == "template":
        (Path.cwd() / ".github" / "ISSUE_TEMPLATE").rmdir()
    elif absent == "script":
        (setup_repo["scripts"] / "issue_forms.py").unlink()
    else:
        setup_repo["tracker"] = None
    code, out = setup(capsys)
    assert code == 0 and "ISSUE_TEMPLATE" not in out
    assert not (setup_repo["scripts"] / "ran").exists()
