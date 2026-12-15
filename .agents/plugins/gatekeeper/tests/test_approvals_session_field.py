"""claim() names the lead's Omnigent session: a `Session:` line in the `Assigned:` record and the issue's optional
`Session` issue field (#2324). An account without the field claims as before, for one lookup and one line."""

from __future__ import annotations

import json
import subprocess
from typing import Any

import pytest
from approvals_harness import approvals, approved, held, labelled, note, pull, specced
from test_approvals import TRACKER, assigned_event, in_project, loop_md
from test_approvals_tracking_fail_closed import (
    EVIDENCE,
    IMPL,
    OTHER,
    claimed,
    tracked,
)
from test_approvals_tracking_fail_closed import LEAD as TRACKED_LEAD
from test_approvals_tracking_fail_closed import (
    issue as tracked_issue,
)

TRACKING = (
    True  # the merge tests below run the real tracking rules (the harness stubs them by default)
)
SERVER, LEAD, WORKER = "https://example.test", "lead-session", "worker-session"
LINK = f"{SERVER}/c/{LEAD}"


@pytest.fixture
def omnigent(monkeypatch: pytest.MonkeyPatch) -> None:
    """A lead's run under Omnigent: the session link it was given (the runner's primary session names no lead, #4287)."""
    monkeypatch.setenv("OMNIGENT_SESSION_LINK", LINK)


def free(number: int) -> dict[str, Any]:
    """An approved issue no one holds, its spec approved by ann."""
    return held(approved(number), events=(labelled("ann"),))


@pytest.mark.usefixtures("omnigent")
def test_the_claim_names_the_lead_s_session_in_its_record_and_the_issue_field(
    assigned: list[tuple[Any, ...]], session_fields: list[tuple[Any, ...]]
) -> None:
    assert approvals.claim(pull(), [free(1)]) == []
    assert assigned == [
        (1, f"Assigned: @ann\nBy: loop\nPR: #7\nSession: {LINK}\n"),
        (1, "ann", True),
        (7, "ann", True),
    ]
    assert session_fields == [("lookup", 1, "Session"), ("set", "ISSUE_1", "FIELD", LINK)]


def test_outside_omnigent_the_record_and_the_field_are_as_before(
    assigned: list[tuple[Any, ...]], session_fields: list[tuple[Any, ...]]
) -> None:
    assert approvals.claim(pull(), [free(1)]) == []
    assert assigned[0] == (1, "Assigned: @ann\nBy: loop\nPR: #7\n")
    assert session_fields == []


@pytest.mark.usefixtures("omnigent")
def test_a_worker_s_claim_names_its_lead_not_itself(
    monkeypatch: pytest.MonkeyPatch,
    assigned: list[tuple[Any, ...]],
    session_fields: list[tuple[Any, ...]],
) -> None:
    monkeypatch.setenv("OMNIGENT_SESSION_ID", WORKER)  # the child's own id, beside its lead's
    assert approvals.claim(pull(), [free(1)]) == []
    assert assigned[0][1].endswith(f"Session: {LINK}\n")
    assert session_fields[-1] == ("set", "ISSUE_1", "FIELD", LINK)
    assert WORKER not in repr((assigned, session_fields))


@pytest.mark.usefixtures("omnigent")
def test_a_refused_field_write_is_one_line_and_never_blocks_the_claim(
    monkeypatch: pytest.MonkeyPatch, assigned: list[tuple[Any, ...]]
) -> None:
    def refuse(issue: str, field: str, text: str) -> None:
        raise subprocess.CalledProcessError(1, "gh", stderr="FORBIDDEN")

    monkeypatch.setattr(approvals, "set_issue_field", refuse)
    assert approvals.claim(pull(), [free(1)]) == [
        "#1: could not set the `Session` field (FORBIDDEN); its `Assigned:` record names the session"
    ]
    assert (1, "ann", True) in assigned and (7, "ann", True) in assigned


@pytest.mark.usefixtures("omnigent")
def test_an_account_without_the_field_claims_for_one_lookup_and_one_line(
    monkeypatch: pytest.MonkeyPatch,
    assigned: list[tuple[Any, ...]],
    session_fields: list[tuple[Any, ...]],
) -> None:
    monkeypatch.setattr(
        approvals,
        "issue_field",
        lambda number, name: (
            session_fields.append(("lookup", number, name)) or (None, f"ISSUE_{number}")
        ),
    )
    lines = approvals.claim(pull(), [free(1), free(2)])
    assert lines == [
        (
            "no issue's `Session` field set (the account has no `Session` issue field); the `Assigned:` record"
            f" names the session. {approvals.SESSION_STEPS}"
        )
    ]
    assert "Field name `Session`, Field type Text" in approvals.SESSION_STEPS
    assert session_fields == [
        ("lookup", 1, "Session")
    ]  # one lookup a run, no write, whatever the issues
    assert [call for call in assigned if len(call) == 2] == [
        (1, f"Assigned: @ann\nBy: loop\nPR: #7\nSession: {LINK}\n"),
        (2, f"Assigned: @ann\nBy: loop\nPR: #7\nSession: {LINK}\n"),
    ]
    assert {(1, "ann", True), (2, "ann", True), (7, "ann", True)} <= set(assigned)
    assert approvals.claim(pull(), [free(3)]) == []  # said once a run, and asked no more
    assert session_fields == [("lookup", 1, "Session")]


@pytest.mark.usefixtures("omnigent")
def test_check_build_exits_0_where_the_account_lacks_the_field(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    assigned: list[tuple[Any, ...]],
    session_fields: list[tuple[Any, ...]],
) -> None:
    in_project(monkeypatch)
    monkeypatch.setattr(
        approvals, "owner_record", lambda _pull: []
    )  # the `Owner:` record is its own test's
    monkeypatch.setattr(approvals, "issue_field", lambda number, name: (None, f"ISSUE_{number}"))
    pr = pull()
    pr["closingIssuesReferences"]["nodes"] = [held(specced(1, "kind:bug"))]
    monkeypatch.setattr(approvals, "pull_request", lambda _pr: pr)
    assert approvals.main(["check", "build", "7"]) == 0
    assert "the account has no `Session` issue field" in capsys.readouterr().out
    assert (1, "loop", True) in assigned
    assert [call for call in session_fields if call[0] == "set"] == []


@pytest.mark.usefixtures("omnigent")
def test_where_graphql_is_refused_rest_finds_the_field_once_and_writes_it(
    monkeypatch: pytest.MonkeyPatch, session_fields: list[tuple[Any, ...]]
) -> None:
    monkeypatch.setattr(approvals.github, "_rest_only", True)
    assert approvals.claim(pull(), [free(1), free(2)]) == []
    assert session_fields == [
        ("rest exists", "Session"),
        ("rest id", "Session"),
        ("rest set", 1, 42, LINK),
        ("rest set", 2, 42, LINK),
    ]


@pytest.mark.usefixtures("omnigent")
def test_a_graphql_refusal_mid_run_falls_back_to_rest(
    monkeypatch: pytest.MonkeyPatch, session_fields: list[tuple[Any, ...]]
) -> None:
    def refuse(number: int, name: str) -> tuple[str | None, str]:
        raise subprocess.CalledProcessError(1, "gh", stderr="HTTP 403: Forbidden")

    monkeypatch.setattr(approvals, "issue_field", refuse)
    assert approvals.claim(pull(), [free(1)]) == []
    assert session_fields[-1] == ("rest set", 1, 42, LINK)


@pytest.mark.usefixtures("omnigent")
def test_over_rest_an_account_without_the_field_pays_one_lookup(
    monkeypatch: pytest.MonkeyPatch, session_fields: list[tuple[Any, ...]]
) -> None:
    monkeypatch.setattr(approvals.github, "_rest_only", True)
    monkeypatch.setattr(
        approvals,
        "rest_has_issue_field",
        lambda name: session_fields.append(("rest exists", name)) and False,
    )
    [line] = approvals.claim(pull(), [free(1), free(2)])
    assert line.startswith(
        "no issue's `Session` field set (the account has no `Session` issue field)"
    )
    assert session_fields == [("rest exists", "Session")]


@pytest.mark.usefixtures("omnigent")
def test_over_rest_a_field_no_issue_carries_yet_is_one_line(
    monkeypatch: pytest.MonkeyPatch, session_fields: list[tuple[Any, ...]]
) -> None:
    monkeypatch.setattr(approvals.github, "_rest_only", True)
    monkeypatch.setattr(approvals, "rest_issue_field_id", lambda name: None)
    [line] = approvals.claim(pull(), [free(1), free(2)])
    assert "REST names the `Session` field's id only once an issue carries a value" in line
    assert [call for call in session_fields if call[0] == "rest set"] == []


def test_check_setup_names_a_missing_field_with_github_s_steps_and_exits_0(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(approvals, "setup_problems", lambda _root: [])
    monkeypatch.setattr(approvals, "project", lambda: (None, ""))
    monkeypatch.setattr(approvals, "mergify_drift", lambda *_a, **_k: None)
    monkeypatch.setattr(approvals, "loop_refs_workflow_gap", lambda *_a, **_k: None)
    monkeypatch.setattr(approvals, "tree_policy", lambda _root: "")
    monkeypatch.setattr(approvals, "rest_has_issue_field", lambda name: False)
    monkeypatch.setattr(
        approvals, "record_session_field", lambda _root: []
    )  # its own test writes a tmp policy
    assert approvals.setup() == 0
    out = capsys.readouterr().out.splitlines()
    assert out[1:] == [
        (
            "setup: the account has no `Session` issue field (optional), so a claim's `Assigned:` record alone"
            " names the lead's Omnigent session."
        ),
        approvals.SESSION_STEPS,
    ]
    monkeypatch.setattr(approvals, "rest_has_issue_field", lambda name: True)
    assert approvals.setup() == 0
    assert "Session" not in capsys.readouterr().out


@pytest.mark.usefixtures("omnigent")
def test_a_failed_lookup_is_one_line_and_never_blocks_the_claim(
    monkeypatch: pytest.MonkeyPatch, assigned: list[tuple[Any, ...]]
) -> None:
    def fail(number: int, name: str) -> tuple[str | None, str]:
        raise subprocess.CalledProcessError(
            1, "gh", stderr="Field 'issueFields' doesn't exist on type 'Repository'"
        )

    monkeypatch.setattr(approvals, "issue_field", fail)
    assert approvals.claim(pull(), [free(1), free(2)]) == [
        (
            "no issue's `Session` field set (Field 'issueFields' doesn't exist on type 'Repository'); the"
            " `Assigned:` record names the session"
        )
    ]
    assert {(1, "ann", True), (2, "ann", True)} <= set(assigned)


def test_the_session_line_leaves_the_record_the_loop_s_own() -> None:
    body = approvals.fold(f"{approvals.ASSIGNED}ann", details=f"By: loop\nPR: #7\nSession: {LINK}")
    issue = held(
        {**approved(1), "comments": {"totalCount": 1, "nodes": [note(body)]}},
        "ann",
        events=(assigned_event("ann", "2099-01-01T00:00:00Z"),),
    )
    assert approvals.assigned_by_loop(issue, "ann")


def test_the_rest_adapter_checks_finds_and_writes_the_field(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[tuple[str, ...], str | None]] = []
    issues = [
        {"issue_field_values": []},
        {"issue_field_values": [{"issue_field_id": 7, "issue_field_name": "Session"}]},
    ]

    def gh(*args: str, data: str | None = None) -> str:
        calls.append((args, data))
        if "issue_field_values=session:-" in args:
            return "[]"
        if "issue_field_values=nothing-here:-" in args:
            raise subprocess.CalledProcessError(1, "gh", stderr="gh: Validation Failed (HTTP 422)")
        return json.dumps(issues)

    monkeypatch.setattr(approvals.github, "gh", gh)
    assert approvals.github.rest_has_issue_field("Session")
    assert not approvals.github.rest_has_issue_field("Nothing here")
    assert approvals.github.rest_issue_field_id("Session") == 7
    assert approvals.github.rest_issue_field_id("Owner") is None
    approvals.github.rest_set_issue_field(1, 7, LINK)
    args, data = calls[-1]
    assert ("-X", "POST") == args[
        1:3
    ] and "repos/{owner}/{repo}/issues/1/issue-field-values" in args
    assert json.loads(data or "") == {"issue_field_values": [{"field_id": 7, "value": LINK}]}


def test_the_adapter_reads_the_field_and_the_issue_in_one_query_and_writes_its_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, ...]] = []
    fields = [{}, {"id": "IF_other", "name": "Priority"}, {"id": "IF_session", "name": "Session"}]

    def gh(*args: str, **_kw: Any) -> str:
        calls.append(args)
        if "setIssueFieldValue" in " ".join(args):
            return ""
        repository = {"issueFields": {"nodes": fields}, "issue": {"id": "I_1"}}
        return json.dumps({"data": {"repository": repository}})

    monkeypatch.setattr(approvals.github, "gh", gh)
    assert approvals.github.issue_field(1, "Session") == ("IF_session", "I_1")
    assert approvals.github.issue_field(1, "Owner") == (None, "I_1")
    [query] = [arg for arg in calls[0] if arg.startswith("query=")]
    assert "issueFields(first: 100)" in query and "issue(number: $n) { id }" in query
    approvals.github.set_issue_field("I_1", "IF_session", LINK)
    write = calls[-1]
    assert "issueFields: [{fieldId: $field, textValue: $text}]" in " ".join(write)
    assert {"issue=I_1", "field=IF_session", f"text={LINK}"} <= set(write)


POLICY_TEXT = "spec:\n  auto: true\n\nloop:\n  cap: 3\n\nchecks:\n  gate: make check\n"


@pytest.mark.usefixtures("omnigent")
def test_a_recorded_id_sets_the_field_over_rest_where_no_issue_holds_a_value_yet(
    monkeypatch: pytest.MonkeyPatch, session_fields: list[tuple[Any, ...]]
) -> None:
    """A cloud claim: GraphQL refused, REST names no id (no issue carries a value), the policy records one."""
    monkeypatch.setattr(approvals.github, "_rest_only", True)
    monkeypatch.setattr(approvals, "rest_issue_field_id", lambda name: None)
    recorded = POLICY_TEXT.replace("cap: 3\n", "cap: 3\n  session_field_id: 77\n")
    monkeypatch.setattr(approvals, "project", lambda: (None, approvals.Policy(recorded)))
    assert approvals.claim(pull(), [free(1), free(2)]) == []
    assert session_fields == [("rest set", 1, 77, LINK), ("rest set", 2, 77, LINK)]


@pytest.mark.usefixtures("omnigent")
def test_without_a_recorded_id_a_cloud_claim_is_as_before(
    monkeypatch: pytest.MonkeyPatch, session_fields: list[tuple[Any, ...]]
) -> None:
    monkeypatch.setattr(approvals.github, "_rest_only", True)
    monkeypatch.setattr(approvals, "rest_issue_field_id", lambda name: None)
    monkeypatch.setattr(approvals, "project", lambda: (None, approvals.Policy(POLICY_TEXT)))
    [line] = approvals.claim(pull(), [free(1)])
    assert "REST names the `Session` field's id only once an issue carries a value" in line
    assert [call for call in session_fields if call[0] == "rest set"] == []


def test_the_policy_s_session_field_id_is_read_from_the_loop_section(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    text = approvals.Policy(POLICY_TEXT.replace("cap: 3\n", "cap: 3\n  session_field_id: 9\n"))
    monkeypatch.setattr(approvals, "project", lambda: (None, text))
    assert approvals.recorded_session_field() == 9
    monkeypatch.setattr(approvals, "project", lambda: (None, approvals.Policy(POLICY_TEXT)))
    assert approvals.recorded_session_field() is None


def test_check_setup_finds_the_field_and_writes_its_id_to_the_policy(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Any
) -> None:
    policy = tmp_path / approvals.POLICY
    policy.write_text(POLICY_TEXT, encoding="utf-8")
    monkeypatch.setattr(approvals, "toplevel", lambda: tmp_path)
    monkeypatch.setattr(approvals, "setup_problems", lambda _root: [])
    monkeypatch.setattr(approvals, "project", lambda: (None, approvals.Policy(policy.read_text())))
    monkeypatch.setattr(approvals, "mergify_drift", lambda *_a, **_k: None)
    monkeypatch.setattr(approvals, "loop_refs_workflow_gap", lambda *_a, **_k: None)
    monkeypatch.setattr(approvals, "tree_policy", lambda _root: "")
    monkeypatch.setattr(approvals, "rest_has_issue_field", lambda name: True)
    monkeypatch.setattr(approvals, "issue_field_database_id", lambda name: 42)  # GraphQL answers
    monkeypatch.setattr(
        approvals, "rest_issue_field_id", lambda name: None
    )  # no issue holds a value
    assert approvals.setup() == 0
    assert "recorded the `Session` field's id 42" in capsys.readouterr().out
    assert "loop:\n  session_field_id: 42" in policy.read_text()
    assert approvals.settings(approvals.Policy(policy.read_text()))["session_field_id"] == 42
    assert approvals.setup() == 0  # recorded: nothing more to write
    assert policy.read_text().count("session_field_id: 42") == 1


def test_check_setup_falls_back_to_rest_when_graphql_gives_no_id(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    policy = tmp_path / approvals.POLICY
    policy.write_text(POLICY_TEXT, encoding="utf-8")
    monkeypatch.setattr(approvals, "project", lambda: (None, approvals.Policy(policy.read_text())))

    def refuse(name: str) -> int | None:
        raise subprocess.CalledProcessError(1, "gh", stderr="HTTP 403: Forbidden")

    monkeypatch.setattr(approvals, "issue_field_database_id", refuse)
    monkeypatch.setattr(approvals, "rest_issue_field_id", lambda name: 5)
    assert approvals.record_session_field(tmp_path)
    assert "session_field_id: 5" in policy.read_text()
    policy.write_text(POLICY_TEXT, encoding="utf-8")
    monkeypatch.setattr(approvals, "rest_issue_field_id", lambda name: None)
    [line] = approvals.record_session_field(tmp_path)
    assert "no issue carries a `Session` value yet" in line


def test_the_adapter_reads_the_field_s_database_id_over_graphql(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    nodes = [
        {},
        {"name": "Priority", "fullDatabaseId": "1"},
        {"name": "Session", "fullDatabaseId": "50381584"},
    ]
    monkeypatch.setattr(
        approvals.github,
        "gh",
        lambda *_a, **_k: json.dumps({"data": {"repository": {"issueFields": {"nodes": nodes}}}}),
    )
    assert approvals.github.issue_field_database_id("Session") == 50381584
    assert approvals.github.issue_field_database_id("Owner") is None


@pytest.mark.usefixtures("omnigent")
def test_a_claim_on_an_issue_the_viewer_already_holds_records_and_sets_the_field(
    assigned: list[tuple[Any, ...]], session_fields: list[tuple[Any, ...]]
) -> None:
    """The issue is assigned to the account running the loop, but no `Assigned:` record exists yet (#4287)."""
    mine = held(approved(1), "loop", events=(labelled("ann"),))
    assert approvals.claim(pull(), [mine]) == []
    assert assigned[0] == (
        1,
        f"Assigned: @ann\nBy: claim\nPreassigned: yes\nPR: #7\nSession: {LINK}\n",
    )
    assert ("set", "ISSUE_1", "FIELD", LINK) in session_fields


@pytest.mark.usefixtures("omnigent")
def test_the_claim_verb_sets_the_field_and_fails_where_a_recorded_field_cannot_be_set(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    assigned: list[tuple[Any, ...]],
    session_fields: list[tuple[Any, ...]],
) -> None:
    in_project(monkeypatch)
    monkeypatch.setattr(approvals, "viewer", lambda: "owner")
    monkeypatch.setattr(approvals, "issue_node", lambda _n: approved(1, "area:web", "kind:bug"))
    assert approvals.main(["claim", "1"]) == 0
    assert ("set", "ISSUE_1", "FIELD", LINK) in session_fields
    assert "#1: claimed" in capsys.readouterr().out

    def refuse(issue: str, field: str, text: str) -> None:
        raise subprocess.CalledProcessError(1, "gh", stderr="FORBIDDEN")

    monkeypatch.setattr(approvals, "set_issue_field", refuse)
    monkeypatch.setattr(approvals, "recorded_session_field", lambda: 42)  # `loop.session_field_id`
    assert approvals.main(["claim", "1"]) == 1
    assert "FORBIDDEN" in capsys.readouterr().out


@pytest.mark.usefixtures("omnigent")
def test_planning_verbs_never_write_the_session_field(
    monkeypatch: pytest.MonkeyPatch,
    session_fields: list[tuple[Any, ...]],
    assigned: list[tuple[Any, ...]],
) -> None:
    """`approve spec` and `check build --issue` plan; only `claim` and `check build <pr>` set the field (#4287)."""
    in_project(monkeypatch)
    monkeypatch.setattr(approvals, "comment", lambda _n, _body: None)
    monkeypatch.setattr(approvals, "label", lambda _n, _name, add: None)
    monkeypatch.setattr(approvals, "issue_node", lambda _n: specced(1, "kind:bug", "needs-owner"))
    assert approvals.main(["approve", "spec", "1"]) == 0
    monkeypatch.setattr(approvals, "unopened", lambda: pull())
    approvals.main(["check", "build", "--issue", "1"])
    assert [call for call in session_fields if call[0] in ("set", "rest set")] == []
    assert assigned == []


POLICIES = {"session_required": "loop:\n  session_required: true\n"}
FIELD_ONLY = "loop:\n  session_field_id: 42\n"  # names the write target; requires no session URL


@pytest.mark.parametrize("policy", POLICIES.values(), ids=POLICIES.keys())
def test_check_merge_enforces_session_tracking_under_a_real_policy(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], policy: str
) -> None:
    """The actual `.gatekeeper.yml` settings, through `check merge`: `Session:` on `Impl:`, the `Owner:` record, the
    claim and the issue's `Session` field (#4287)."""
    fields: dict[int, str | None] = {1: TRACKED_LEAD}
    monkeypatch.setattr(approvals, "rest_issue_field_value", lambda number, name: fields[number])
    monkeypatch.setattr(approvals, "required_checks", lambda _base: {"check"})
    in_project(monkeypatch)
    monkeypatch.setattr(approvals, "project", lambda: (TRACKER, loop_md(policy)))

    def merge(pr: dict[str, Any], closing: dict[str, Any]) -> tuple[int, str]:
        pr["closingIssuesReferences"]["nodes"] = [closing]
        monkeypatch.setattr(approvals, "pull_request", lambda _n: pr)
        code = approvals.main(["check", "merge", "7"])
        return code, capsys.readouterr().out

    owner = (note(f"Owner: {TRACKED_LEAD}\n"),)
    assert merge(tracked(comments=owner), tracked_issue())[0] == 0
    code, out = merge(tracked(f"{EVIDENCE}\nImpl: {IMPL}\n", comments=owner), tracked_issue())
    assert code == 1 and "no session part" in out
    code, out = merge(tracked(), tracked_issue())
    assert code == 1 and "has no `Owner:` record" in out
    code, out = merge(tracked(comments=(note(f"Owner: {OTHER}\n"),)), tracked_issue())
    assert code == 1 and "not the active lead" in out
    code, out = merge(tracked(comments=owner), tracked_issue(comments=()))
    assert code == 1 and "no active claim" in out
    code, out = merge(tracked(comments=owner, assignee=False), tracked_issue())
    assert code == 1 and "PR #7: has no assignee" in out
    fields[1] = None
    code, out = merge(tracked(comments=owner), tracked_issue())
    assert code == 1 and "`Session` field is empty" in out
    fields[1] = OTHER
    code, out = merge(tracked(comments=owner), tracked_issue())
    assert code == 1 and f"holds {OTHER}" in out
    # a hand-over moves the lead: the new session must be the owner and the field
    handed = tracked_issue(comments=(claimed(), claimed(OTHER, "Handover")))
    fields[1] = OTHER
    assert merge(tracked(comments=(note(f"Owner: {OTHER}\n"),)), handed)[0] == 0
    code, out = merge(tracked(comments=owner), handed)
    assert code == 1 and f"not the active lead {OTHER}" in out


@pytest.mark.parametrize("policy", POLICIES.values(), ids=POLICIES.keys())
def test_check_merge_fails_closed_on_an_untracked_closed_issue_of_an_open_pr(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], policy: str
) -> None:
    """A second closing reference, closed some other way and never claimed, drops out of no check on an open PR
    (#4287); an already merged PR's closed issues stay a historical check."""
    monkeypatch.setattr(approvals, "rest_issue_field_value", lambda number, name: TRACKED_LEAD)
    monkeypatch.setattr(approvals, "required_checks", lambda _base: {"check"})
    in_project(monkeypatch)
    monkeypatch.setattr(approvals, "project", lambda: (TRACKER, loop_md(policy)))
    second = tracked_issue(comments=(), assignee=False)
    second["number"], second["state"] = 2, "CLOSED"
    owner = (note(f"Owner: {TRACKED_LEAD}\n"),)
    pr = tracked(comments=owner)
    pr["closingIssuesReferences"]["nodes"] = [tracked_issue(), second]
    monkeypatch.setattr(approvals, "pull_request", lambda _n: pr)
    for point in ("session", "merge"):
        code = approvals.main(["check", point, "7"])
        out = capsys.readouterr().out
        assert code == 1 and "#2: has no active claim" in out and "#2: has no assignee" in out, out
    pr["state"] = "MERGED"
    gaps = approvals.tracking_gaps(pr, [tracked_issue(), second], "loop")
    assert all("#2" not in line for line in gaps), gaps


# `loop.session_field_id` and `loop.session_required` are two settings: the field id is where a session link is written
# when a run has one, and only `session_required: true` makes a run without one fail (#4287)


def pinned_field(monkeypatch: pytest.MonkeyPatch) -> approvals.Policy:
    monkeypatch.setattr(approvals, "recorded_session_field", lambda: 42)
    return approvals.Policy(FIELD_ONLY)


def test_a_field_id_without_session_required_lets_a_local_runner_claim_with_no_link(
    monkeypatch: pytest.MonkeyPatch,
    assigned: list[tuple[Any, ...]],
    session_fields: list[tuple[Any, ...]],
) -> None:
    loop = pinned_field(monkeypatch)
    assert approvals.claim(pull(), [free(1)], loop) == []
    assert assigned == [
        (1, "Assigned: @ann\nBy: loop\nPR: #7\n"),
        (1, "ann", True),
        (7, "ann", True),
    ]
    assert [c for c in session_fields if c[0] == "set"] == []


@pytest.mark.parametrize("point", ["session", "merge"])
def test_a_field_id_without_session_required_passes_the_checks_for_a_local_runner(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], point: str
) -> None:
    monkeypatch.setattr(approvals, "required_checks", lambda _base: {"check"})
    in_project(monkeypatch)
    monkeypatch.setattr(approvals, "project", lambda: (TRACKER, loop_md(FIELD_ONLY)))
    local = tracked(f"{EVIDENCE}\nImpl: {IMPL}\n")
    local["closingIssuesReferences"]["nodes"] = [
        tracked_issue(comments=(approvals.fold("Assigned: @ann", details="By: loop\nPR: #7"),))
    ]
    monkeypatch.setattr(approvals, "pull_request", lambda _n: local)
    assert approvals.main(["check", point, "7"]) == 0, capsys.readouterr().out


@pytest.mark.usefixtures("omnigent")
def test_a_field_id_without_session_required_writes_the_link_where_a_run_has_one(
    monkeypatch: pytest.MonkeyPatch,
    assigned: list[tuple[Any, ...]],
    session_fields: list[tuple[Any, ...]],
) -> None:
    loop = pinned_field(monkeypatch)
    assert approvals.claim(pull(), [free(1)], loop) == []
    assert assigned[0] == (1, f"Assigned: @ann\nBy: loop\nPR: #7\nSession: {LINK}\n")
    assert ("set", "ISSUE_1", "FIELD", LINK) in session_fields
    owners: list[tuple[int, str]] = []
    monkeypatch.setattr(approvals, "comment", lambda number, body: owners.append((number, body)))
    assert approvals.owner_record(pull()) == []
    assert owners == [(7, f"Owner: {LINK}\n")]

    def refuse(issue: str, field: str, text: str) -> None:
        raise subprocess.CalledProcessError(1, "gh", stderr="FORBIDDEN")

    monkeypatch.setattr(approvals, "set_issue_field", refuse)
    lines = approvals.claim(pull(), [free(2)], loop)
    assert lines and all(
        isinstance(line, approvals.Fatal) for line in lines
    )  # the named field must be set


def test_session_required_refuses_a_claim_with_no_link_before_any_write(
    monkeypatch: pytest.MonkeyPatch,
    assigned: list[tuple[Any, ...]],
    session_fields: list[tuple[Any, ...]],
) -> None:
    monkeypatch.setattr(approvals, "recorded_session_field", lambda: None)
    loop = approvals.Policy(POLICIES["session_required"])
    lines = approvals.claim(pull(), [free(1)], loop)
    assert lines and all(isinstance(line, approvals.Fatal) for line in lines)
    assert "`loop.session_required`" in lines[0]
    assert assigned == [] and [c for c in session_fields if c[0] == "set"] == []
