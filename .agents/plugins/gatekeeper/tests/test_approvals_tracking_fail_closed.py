"""A loop PR is tracked fail-closed (#4287): `check session` and `check merge` refuse a body with no `Impl:` line, an
issue with no active claim or assignee, a PR with no assignee; a repo that opted into sessions (`loop.session_required: true`, the only opt-in;
`loop.session_field_id` names the write target and requires nothing) also needs the session URL, the `Owner:` record and the issue `Session` field. `claim()`
records on an issue already assigned and fails closed, `session_link()` never reads the runner's primary session, and
the check verbs print one JSON document under `--json`, with the verb's exit code."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from approvals_harness import VERDICT, approvals, approved, held, labelled, note, pull
from test_approvals import in_project

TRACKING = True  # the harness's `untracked` stub leaves this module the real rules
SERVER = "https://example.test"
LEAD, OTHER = f"{SERVER}/c/{'1' * 32}", f"{SERVER}/c/{'2' * 32}"
IMPL = "codex/gpt-5/high"  # not the verdict's family, so the verifier rule holds nothing
SESSION_IMPL = f"Impl: {IMPL} · Session: {LEAD}"
EVIDENCE = "## Evidence\n\nlog line\n"
OPTED_IN = "loop:\n  session_required: true\n"


def claimed(session: str = LEAD, record: str = "Assigned") -> str:
    return approvals.fold(f"{record}: @ann", details=f"By: loop\nPR: #7\nSession: {session}")


def issue(*, comments: tuple[str, ...] | None = None, assignee: bool = True) -> dict[str, Any]:
    """Closing issue 1, its spec approved, assigned to ann and claimed by the lead unless a test says otherwise."""
    found = approved(1, "area:web", "kind:bug")
    notes = (claimed(),) if comments is None else comments
    found["comments"]["nodes"] += [note(body) for body in notes]
    return held(found, *(["ann"] if assignee else []), events=(labelled("ann"),))


def free() -> dict[str, Any]:
    """An approved, categorised issue no one holds and no claim names: what `check build` claims."""
    return held(approved(1, "area:web", "kind:bug"), events=(labelled("ann"),))


def tracked(
    body: str = f"{EVIDENCE}\n{SESSION_IMPL}\n", assignee: bool = True, **fields: Any
) -> dict[str, Any]:
    pr = pull(reviews=(VERDICT,), body=body, **fields)
    pr["assignees"] = {"nodes": [{"login": "ann"}] if assignee else []}
    return pr


def run(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    point: str,
    pr: dict[str, Any],
    *issues: dict[str, Any],
    flags: tuple[str, ...] = (),
) -> tuple[int, str]:
    """`check <point> 7` over `pr` and its closing `issues`, in the fixture project."""
    in_project(monkeypatch)
    pr["closingIssuesReferences"]["nodes"] = list(issues)
    monkeypatch.setattr(approvals, "pull_request", lambda _n: pr)
    monkeypatch.setattr(approvals, "required_checks", lambda _base: {"check"})
    code = approvals.main(["check", point, "7", *flags])
    return code, capsys.readouterr().out


@pytest.fixture
def plain(monkeypatch: pytest.MonkeyPatch) -> None:
    """A repo with no session tracking: neither `session_required` nor `session_field_id`."""
    monkeypatch.setattr(approvals, "session_opted_in", lambda _loop: False)


@pytest.fixture
def opted_in(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, str]]:
    """A repo that asks for sessions; each issue's REST `Session` field is read from the returned list's mapping."""
    monkeypatch.setattr(approvals, "session_opted_in", lambda _loop: True)
    values: dict[int, str | None] = {1: LEAD}
    monkeypatch.setattr(approvals, "rest_issue_field_value", lambda number, name: values[number])
    return values  # type: ignore[return-value]


def test_a_non_session_repo_passes_with_impl_a_claim_and_assignees(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], plain: None
) -> None:
    body = f"{EVIDENCE}\nImpl: {IMPL}\n"
    claim = (
        approvals.fold("Assigned: @ann", details="By: loop\nPR: #7"),
    )  # a claim with no session
    for point in ("session", "merge"):
        code, out = run(monkeypatch, capsys, point, tracked(body), issue(comments=claim))
        assert code == 0, out


@pytest.mark.parametrize("point", ["session", "merge"])
def test_a_loop_pr_with_no_impl_line_fails_closed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], plain: None, point: str
) -> None:
    code, out = run(monkeypatch, capsys, point, tracked(EVIDENCE), issue())
    assert code == 1
    assert "has no `Impl:` line" in out


def test_an_outside_pr_keeps_exit_4_and_a_bot_pr_is_left_alone(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], plain: None
) -> None:
    monkeypatch.setattr(approvals, "outside", lambda _pull, _loop: "PR #7 is outside the loop")
    for point in ("session", "merge"):
        code, _ = run(monkeypatch, capsys, point, pull(body=EVIDENCE))
        assert code == approvals.OUTSIDE


def test_a_bot_pr_a_policy_exempts_is_left_alone(
    monkeypatch: pytest.MonkeyPatch, plain: None
) -> None:
    monkeypatch.setattr(approvals, "exempt", lambda _pull, _loop: True)
    assert approvals.tracking_gaps(pull(body=EVIDENCE), [], "loop") == []
    monkeypatch.setattr(approvals, "exempt", lambda _pull, _loop: False)
    monkeypatch.setattr(approvals, "reverts", lambda _pull: (5, []))  # a verified exact revert too
    assert approvals.tracking_gaps(pull(body="Reverts #5\n"), [], "loop") == []


@pytest.mark.parametrize(
    ("pr", "closing", "wanted"),
    [
        (tracked(assignee=False), issue(), "PR #7: has no assignee"),
        (tracked(), issue(comments=()), "#1: has no active claim"),
        (tracked(), issue(comments=(claimed(record="Released"),)), "#1: has no active claim"),
        (tracked(), issue(assignee=False), "#1: has no assignee"),
    ],
)
def test_a_missing_claim_or_assignee_fails_check_merge_and_check_session(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    plain: None,
    pr: dict[str, Any],
    closing: dict[str, Any],
    wanted: str,
) -> None:
    for point in ("session", "merge"):
        code, out = run(monkeypatch, capsys, point, dict(pr), closing)
        assert code == 1 and wanted in out, out


def test_a_handover_is_an_active_claim() -> None:
    kept = issue(comments=(claimed(OTHER), claimed(LEAD, "Handover")))
    assert approvals.claim_record(kept) == ("Handover: @ann", LEAD)
    assert approvals.handover_session([kept]) == LEAD


def test_with_sessions_required_check_merge_needs_session_owner_and_field(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    opted_in: dict[int, str | None],
) -> None:
    owned = (note(f"Owner: {LEAD}\n"),)
    good = tracked(comments=owned)
    assert run(monkeypatch, capsys, "merge", good, issue())[0] == 0
    # `Impl:` with no `Session:` part
    code, out = run(
        monkeypatch,
        capsys,
        "merge",
        tracked(f"{EVIDENCE}\nImpl: {IMPL}\n", comments=owned),
        issue(),
    )
    assert code == 1 and "no session part" in out
    # no `Owner:` record, then one naming another session
    code, out = run(monkeypatch, capsys, "merge", tracked(), issue())
    assert code == 1 and "has no `Owner:` record" in out
    code, out = run(
        monkeypatch, capsys, "merge", tracked(comments=(note(f"Owner: {OTHER}\n"),)), issue()
    )
    assert code == 1 and f"names {OTHER}" in out
    # the newest `Handover:` session is an owner
    handed = issue(comments=(claimed(), claimed(OTHER, "Handover")))
    opted_in[1] = OTHER
    code, out = run(
        monkeypatch, capsys, "merge", tracked(comments=(note(f"Owner: {OTHER}\n"),)), handed
    )
    assert code == 0, out
    # an empty or other `Session` field
    for value, wanted in ((None, "field is empty"), (OTHER, f"holds {OTHER}")):
        opted_in[1] = value
        code, out = run(monkeypatch, capsys, "merge", tracked(comments=owned), issue())
        assert code == 1 and wanted in out, out


def test_the_policy_opts_in_by_session_required_alone() -> None:
    policy = approvals.Policy
    assert approvals.session_opted_in(policy(OPTED_IN)) is True
    # a recorded field id names where a link is written; it requires none
    assert approvals.session_opted_in(policy("loop:\n  session_field_id: 7\n")) is False
    assert approvals.session_opted_in(policy("loop:\n  session_required: false\n")) is False
    assert approvals.session_opted_in(policy("loop:\n  cap: 3\n")) is False
    assert approvals.session_opted_in(None) is False


# --- claim() ---


@pytest.fixture
def link(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOOP_SESSION_URL", LEAD)


@pytest.mark.usefixtures("link")
def test_claim_records_and_sets_the_field_on_an_issue_already_assigned(
    assigned: list[tuple[Any, ...]], session_fields: list[tuple[Any, ...]]
) -> None:
    mine = held(approved(1), "loop", events=(labelled("ann"),))
    assert approvals.claim(pull(), [mine]) == []
    assert assigned[0] == (
        1,
        f"Assigned: @ann\nBy: claim\nPreassigned: yes\nPR: #7\nSession: {LEAD}\n",
    )
    assert ("set", "ISSUE_1", "FIELD", LEAD) in session_fields
    assert (7, "loop", True) in assigned  # the PR gets the issue's assignee


@pytest.mark.usefixtures("link")
def test_claim_writes_nothing_again_where_an_active_claim_exists(
    assigned: list[tuple[Any, ...]],
) -> None:
    assert approvals.claim(pull(), [issue()]) == []
    assert [call for call in assigned if len(call) == 2] == []


@pytest.mark.usefixtures("link")
@pytest.mark.parametrize("failing", ["comment", "assign", "field"])
def test_claim_fails_closed_when_a_write_is_refused(
    monkeypatch: pytest.MonkeyPatch, failing: str, session_fields: list[tuple[Any, ...]]
) -> None:
    refuse = subprocess.CalledProcessError(1, "gh", stderr="FORBIDDEN")

    def boom(*_args: Any, **_kwargs: Any) -> None:
        raise refuse

    target = {"comment": "comment", "assign": "assign", "field": "set_issue_field"}[failing]
    monkeypatch.setattr(approvals, target, boom)
    monkeypatch.setattr(
        approvals, "recorded_session_field", lambda: 42
    )  # `loop.session_field_id` is set
    lines = approvals.claim(pull(), [held(approved(1), events=(labelled("ann"),))])
    assert lines and all(isinstance(line, approvals.Fatal) for line in lines)
    assert "FORBIDDEN" in lines[0]


@pytest.mark.usefixtures("link")
def test_check_build_exits_1_when_the_claim_cannot_be_written(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def boom(*_args: Any, **_kwargs: Any) -> None:
        raise subprocess.CalledProcessError(1, "gh", stderr="FORBIDDEN")

    monkeypatch.setattr(approvals, "comment", boom)
    monkeypatch.setattr(approvals, "owner_record", lambda _pull: [])
    code, out = run(monkeypatch, capsys, "build", tracked(), free())
    assert code == 1 and "could not record the claim" in out


@pytest.mark.usefixtures("link")
def test_a_session_required_build_with_no_session_link_exits_1(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    opted_in: dict[int, str | None],
) -> None:
    monkeypatch.delenv("LOOP_SESSION_URL")
    code, out = run(monkeypatch, capsys, "build", tracked(), free())
    assert code == 1 and "names no session" in out


@pytest.mark.usefixtures("link")
def test_planning_never_writes_the_session_field(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    assigned: list[tuple[Any, ...]],
    session_fields: list[tuple[Any, ...]],
) -> None:
    in_project(monkeypatch)
    monkeypatch.setattr(approvals, "issue_node", lambda _n: issue(comments=()))
    monkeypatch.setattr(approvals, "unopened", lambda: pull())
    approvals.main(["check", "build", "--issue", "1"])
    assert [call for call in session_fields if call[0] in ("set", "rest set")] == []
    assert [call for call in assigned if len(call) == 2] == []


# --- session_link() ---


def test_session_link_takes_loop_then_omnigent_url_then_the_legacy_link(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in ("LOOP_SESSION_URL", "OMNIGENT_SESSION_URL", "OMNIGENT_SESSION_LINK"):
        monkeypatch.delenv(name, raising=False)
    third, second, first = f"{SERVER}/c/legacy", f"{SERVER}/c/url", f"{SERVER}/c/loop"
    monkeypatch.setenv("OMNIGENT_SESSION_LINK", third)
    assert approvals.session_link() == third
    monkeypatch.setenv("OMNIGENT_SESSION_URL", second + "/")
    assert approvals.session_link() == second
    monkeypatch.setenv("LOOP_SESSION_URL", first)
    assert approvals.session_link() == first
    monkeypatch.setenv("LOOP_SESSION_URL", "not a link")  # a malformed one is skipped
    assert approvals.session_link() == second


def test_session_link_never_falls_back_to_the_runners_primary_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in ("LOOP_SESSION_URL", "OMNIGENT_SESSION_URL", "OMNIGENT_SESSION_LINK"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OMNIGENT_RUNNER_PRIMARY_SESSION_ID", "manager")
    monkeypatch.setenv("RUNNER_SERVER_URL", SERVER)
    assert approvals.session_link() is None


# --- --json and the Check Run ---


def one_document(out: str) -> dict[str, Any]:
    assert len(out.strip().splitlines()) == 1, out  # a single document, no human lines beside it
    found: dict[str, Any] = json.loads(out)
    return found


@pytest.mark.parametrize(
    ("point", "pr", "closing", "code"),
    [
        ("session", tracked(), issue(), 0),
        ("session", tracked(EVIDENCE), issue(), 1),
        ("merge", tracked(), issue(), 0),
        ("merge", tracked(EVIDENCE), issue(), 1),
        ("build", tracked(), free(), 0),
        (
            "build",
            tracked(),
            held(approved(1, "area:web"), events=(labelled("ann"),)),
            1,
        ),  # no category label: refused
    ],
)
def test_json_or_check_run_documents_carry_the_exit_code(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    plain: None,
    point: str,
    pr: dict[str, Any],
    closing: dict[str, Any],
    code: int,
) -> None:
    monkeypatch.setattr(approvals, "owner_record", lambda _pull: [])
    got, out = run(monkeypatch, capsys, point, dict(pr), closing, flags=("--json",))
    document = one_document(out)
    assert got == code == document["exit"]
    assert document["ok"] is (code == 0)
    assert document["pr"] == 7


def test_json_or_check_run_waiting_and_outside_keep_their_exit_codes(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], plain: None
) -> None:
    monkeypatch.setattr(approvals, "outside", lambda _pull, _loop: "PR #7 is outside the loop")
    got, out = run(monkeypatch, capsys, "session", pull(body=EVIDENCE), flags=("--json",))
    assert got == approvals.OUTSIDE and one_document(out)["state"] == "outside"
    got, out = run(monkeypatch, capsys, "merge", pull(body=EVIDENCE), flags=("--json",))
    assert got == approvals.OUTSIDE and one_document(out)["exit"] == approvals.OUTSIDE


def test_json_or_check_run_session_document_has_the_issues_shape(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    opted_in: dict[int, str | None],
) -> None:
    pr = tracked(comments=(note(f"Owner: {LEAD}\n"),))
    code, out = run(monkeypatch, capsys, "session", pr, issue(), flags=("--json",))
    document = one_document(out)
    assert code == 0
    assert {
        key: document[key]
        for key in ("pr", "ok", "session_url", "impl", "owner_url", "claimed_issues", "missing")
    } == {
        "pr": 7,
        "ok": True,
        "session_url": LEAD,
        "impl": SESSION_IMPL,
        "owner_url": LEAD,
        "claimed_issues": [1],
        "missing": [],
    }


def test_json_or_check_run_session_document_names_the_validated_lead_only(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    opted_in: dict[int, str | None],
) -> None:
    owned = (note(f"Owner: {LEAD}\n"),)
    _, out = run(
        monkeypatch, capsys, "session", tracked(comments=owned), issue(), flags=("--json",)
    )
    document = one_document(out)
    assert document["session_url"] == LEAD and "check_run" not in document
    # a PR whose `Impl:` names no valid session names no lead, and fails
    bad = tracked(f"{EVIDENCE}\nImpl: {IMPL} · Session: javascript:alert(1)\n", comments=owned)
    code, out = run(monkeypatch, capsys, "session", bad, issue(), flags=("--json",))
    document = one_document(out)
    assert code == 1 and document["ok"] is False and document["session_url"] is None


# --- the review's findings (fix round 1) ---


def early_claimed() -> dict[str, Any]:
    """Issue 1 with an early `claim`'s record (no session, no assignee) and no assignee: what `claim <issue>` leaves."""
    found = approved(1, "area:web", "kind:bug")
    found["comments"]["nodes"].append(note(approvals.fold("Assigned: @ann", details="By: claim")))
    return held(found, events=(labelled("ann"),))


def test_f1_build_assigns_the_issue_and_the_pr_after_an_early_claim_and_sets_the_field(
    monkeypatch: pytest.MonkeyPatch,
    assigned: list[tuple[Any, ...]],
    session_fields: list[tuple[Any, ...]],
) -> None:
    monkeypatch.setenv("LOOP_SESSION_URL", LEAD)
    assert approvals.claim(pull(), [early_claimed()]) == []
    assert (1, "ann", True) in assigned and (7, "ann", True) in assigned
    # the early claim's record assigned no one, so the assignment made now is recorded as the loop's
    records = [call for call in assigned if len(call) == 2]
    assert len(records) == 1 and records[0][0] == 1 and "\nBy: loop\n" in records[0][1]
    assert ("set", "ISSUE_1", "FIELD", LEAD) in session_fields


def test_f1_a_policy_that_asks_for_sessions_fails_before_any_write_and_a_retry_repairs(
    monkeypatch: pytest.MonkeyPatch,
    assigned: list[tuple[Any, ...]],
    session_fields: list[tuple[Any, ...]],
) -> None:
    monkeypatch.setattr(approvals, "session_opted_in", lambda _loop: True)
    lines = approvals.claim(pull(), [free()])
    assert lines and all(isinstance(line, approvals.Fatal) for line in lines)
    assert "names no session" in lines[0]
    assert assigned == [] and [c for c in session_fields if c[0] in ("set", "rest set")] == []
    monkeypatch.setenv("LOOP_SESSION_URL", LEAD)  # the retry, with the link
    assert approvals.claim(pull(), [free()]) == []
    assert ("set", "ISSUE_1", "FIELD", LEAD) in session_fields and (1, "ann", True) in assigned


def test_f6_a_claim_over_an_assignment_the_account_held_is_never_the_loops_to_undo() -> None:
    mine = held(approved(1), "loop", events=(labelled("ann"),))
    assert approvals.claim.__doc__ and "Preassigned" in approvals.claim.__doc__
    record = approvals.fold("Assigned: @loop", details="By: claim\nPreassigned: yes\nPR: #7")
    kept = {**mine, "comments": {"nodes": [*mine["comments"]["nodes"], note(record)]}}
    assert approvals.assigned_by_loop(kept, "loop") is False
    plain = approvals.fold("Assigned: @loop", details="By: loop\nPR: #7")
    loops = {**mine, "comments": {"nodes": [*mine["comments"]["nodes"], note(plain)]}}
    assert approvals.assigned_by_loop(loops, "loop") is True


@pytest.mark.parametrize("point", ["build", "merge", "session"])
def test_f2_a_forge_read_error_is_one_json_document_and_exit_1(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    plain: None,
    point: str,
) -> None:
    in_project(monkeypatch)

    def refuse(_number: int) -> dict[str, Any]:
        raise subprocess.CalledProcessError(1, "gh", stderr="HTTP 502")

    monkeypatch.setattr(approvals, "pull_request", refuse)
    code = approvals.main(["check", point, "7", "--json"])
    document = one_document(capsys.readouterr().out)
    assert code == 1 == document["exit"] and document["ok"] is False
    assert document["state"] == "refused" and "HTTP 502" in document["errors"][0]


def test_f2_json_or_check_run_a_pending_merge_is_exit_3_and_a_waiting_document(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], plain: None
) -> None:
    pr = tracked(checks=(("check", "IN_PROGRESS"),))
    code, out = run(monkeypatch, capsys, "merge", pr, issue(), flags=("--json",))
    document = one_document(out)
    assert code == approvals.WAITING == document["exit"]
    assert document["state"] == "waiting" and document["ok"] is False


def test_f3_after_a_handover_the_new_lead_is_the_link_and_a_stale_owner_or_field_fails(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    opted_in: dict[int, str | None],
) -> None:
    handed = issue(comments=(claimed(), claimed(OTHER, "Handover")))
    new_owner = (note(f"Owner: {OTHER}\n"),)
    opted_in[1] = OTHER
    code, out = run(
        monkeypatch, capsys, "session", tracked(comments=new_owner), handed, flags=("--json",)
    )
    document = one_document(out)
    assert code == 0 and document["session_url"] == OTHER
    # the owner still names the lead before the handover
    stale = (note(f"Owner: {LEAD}\n"),)
    code, out = run(monkeypatch, capsys, "merge", tracked(comments=stale), handed)
    assert code == 1 and f"not the active lead {OTHER}" in out
    # and so does the issue field
    opted_in[1] = LEAD
    code, out = run(monkeypatch, capsys, "merge", tracked(comments=new_owner), handed)
    assert code == 1 and f"holds {LEAD}, not the active lead {OTHER}" in out


@pytest.mark.parametrize(
    "tail",
    [
        " · Session: typo · Session: " + LEAD,
        " · Session: " + LEAD + " · Session: " + OTHER,
        " · Session: typo",
    ],
)
def test_f4_only_the_one_validated_session_token_is_published(
    monkeypatch: pytest.MonkeyPatch, opted_in: dict[int, str | None], tail: str
) -> None:
    pr = tracked(f"{EVIDENCE}\nImpl: {IMPL}{tail}\n", comments=(note(f"Owner: {LEAD}\n"),))
    assert approvals.impl_session(pr) is None
    report = approvals.session_report(pr, [issue()], "loop")
    assert report["ok"] is False and report["session_url"] is None
    assert any("`Impl:` line has" in line and "Session" in line for line in report["missing"])


@pytest.mark.parametrize(
    "impl", ["Impl:", "Impl: codex", "Impl: codex/gpt", "Impl: codex//high", "Impl: a/b/c/d"]
)
@pytest.mark.parametrize("point", ["session", "merge"])
def test_f5_an_impl_line_needs_harness_model_and_effort(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    plain: None,
    impl: str,
    point: str,
) -> None:
    code, out = run(monkeypatch, capsys, point, tracked(f"{EVIDENCE}\n{impl}\n"), issue())
    assert code == 1 and "<harness>/<model>/<effort>" in out


def test_f5_a_complete_signature_with_an_unknown_effort_passes(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], plain: None
) -> None:
    code, out = run(
        monkeypatch, capsys, "session", tracked(f"{EVIDENCE}\nImpl: codex/gpt-5/?\n"), issue()
    )
    assert code == 0, out


@pytest.mark.parametrize("point", ["session", "merge"])
def test_f8_a_reverts_line_that_is_no_exact_revert_exempts_nothing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], plain: None, point: str
) -> None:
    pr = tracked(
        f"{EVIDENCE}\nReverts other/repo#5\n"
    )  # no `Impl:`, and a PR of another repository
    code, out = run(monkeypatch, capsys, point, pr, issue())
    assert code == 1 and "has no `Impl:` line" in out


@pytest.mark.parametrize("point", ["build", "merge", "session"])
def test_json_or_check_run_a_preflight_that_fails_is_one_refused_document(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    point: str,
) -> None:
    """Origin and upstream with no gh default: `one_repo` refuses before any check runs, as the verb's document."""
    monkeypatch.chdir(tmp_path)
    for cmd in (
        ["init", "-q"],
        ["remote", "add", "origin", "https://github.com/a/one.git"],
        ["remote", "add", "upstream", "https://github.com/b/two.git"],
    ):
        subprocess.run(["git", *cmd], check=True, capture_output=True)
    code = approvals.main(["check", point, "7", "--json"])
    document = one_document(capsys.readouterr().out)
    assert code == 1 == document["exit"] and document["ok"] is False
    assert document["state"] == "refused" and document["point"] == point
    assert any("gh repo set-default" in e for e in document["errors"])


@pytest.mark.parametrize("point", ["build", "merge", "session"])
@pytest.mark.parametrize("raised", ["lookup", "exit", "os"])
def test_json_or_check_run_a_policy_lookup_or_exit_that_fails_is_one_document(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    point: str,
    raised: str,
) -> None:
    errors = {
        "lookup": subprocess.CalledProcessError(1, ["gh"], stderr="HTTP 502"),
        "exit": SystemExit("fatal: no remote"),
        "os": OSError("no such file"),
    }
    in_project(monkeypatch)

    def failing(*_a: Any, **_k: Any) -> Any:
        raise errors[raised]

    monkeypatch.setattr(approvals, "one_repo", lambda: None)
    monkeypatch.setattr(approvals, "pull_request", failing)
    monkeypatch.setattr(approvals, "project", failing)
    code = approvals.main(["check", point, "7", "--json"])
    document = one_document(capsys.readouterr().out)
    assert code == 1 == document["exit"] and document["state"] == "refused"
    assert document["errors"] and document["ok"] is False


def preassigned_issue(*comments: str) -> dict[str, Any]:
    found = held(approved(1), "ann", events=(labelled("ann"),))
    found["comments"]["nodes"] += [note(body) for body in comments]
    return found


def test_f6_an_early_claim_over_a_preassigned_issue_is_a_persons_and_release_keeps_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LOOP_SESSION_URL", LEAD)
    posted: list[str] = []
    in_project(monkeypatch)
    monkeypatch.setattr(approvals, "issue_node", lambda _n: preassigned_issue())
    monkeypatch.setattr(approvals, "comment", lambda _n, body: posted.append(body))
    monkeypatch.setattr(approvals, "session_field", lambda *_a: None)
    monkeypatch.setattr(approvals, "viewer", lambda: "ann")
    assert approvals.claim_verb(1) == 0
    assert "Preassigned: yes" in approvals.machine(posted[0])
    # `check build` finds that record and writes none: the issue's provenance stays a person's
    assert approvals.assigned_by_loop(preassigned_issue(posted[0]), "ann") is False


def test_f6_an_early_claim_on_an_unassigned_issue_is_the_loops(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LOOP_SESSION_URL", LEAD)
    posted: list[str] = []
    in_project(monkeypatch)
    monkeypatch.setattr(approvals, "issue_node", lambda _n: held(approved(1)))
    monkeypatch.setattr(approvals, "comment", lambda _n, body: posted.append(body))
    monkeypatch.setattr(approvals, "session_field", lambda *_a: None)
    monkeypatch.setattr(approvals, "viewer", lambda: "ann")
    assert approvals.claim_verb(1) == 0
    assert "Preassigned" not in posted[0]


def test_f6_an_old_loop_claim_before_a_release_is_not_the_epoch_of_a_later_preassigned_one() -> (
    None
):
    old = approvals.fold("Assigned: @ann", details="By: loop\nPR: #7")
    released = approvals.fold("Released: @ann", details="By: claim")
    fresh = approvals.fold("Assigned: @ann", details="By: claim\nPreassigned: yes\nPR: #7")
    assert approvals.assigned_by_loop(preassigned_issue(old, released, fresh), "ann") is False
    assert approvals.assigned_by_loop(preassigned_issue(old, released), "ann") is False
    assert approvals.assigned_by_loop(preassigned_issue(old), "ann") is True


def swapped(*comments: str) -> dict[str, Any]:
    return issue(comments=comments)


def test_f10_a_released_handover_is_no_lead_after_a_fresh_claim(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    opted_in: dict[int, str | None],
) -> None:
    again = swapped(
        claimed(LEAD),
        claimed(OTHER, "Handover"),
        claimed(OTHER, "Released"),
        claimed(LEAD),
    )
    assert approvals.handover_session([again]) is None
    owned = (note(f"Owner: {LEAD}\n"),)
    for point in ("session", "merge"):
        code, out = run(monkeypatch, capsys, point, tracked(comments=owned), again)
        assert code == 0, out
    code, out = run(
        monkeypatch, capsys, "session", tracked(comments=owned), again, flags=("--json",)
    )
    assert one_document(out)["session_url"] == LEAD
    # Owner and field left at the released B: both fail
    opted_in[1] = OTHER
    stale = (note(f"Owner: {OTHER}\n"),)
    for point in ("session", "merge"):
        code, out = run(monkeypatch, capsys, point, tracked(comments=stale), again)
        assert code == 1 and f"not the active lead {LEAD}" in out, out


@pytest.mark.parametrize(
    "bad", ["https://host:bad/c/" + "1" * 32, "https://host:99999/c/" + "1" * 32]
)
def test_f11_session_link_an_impl_url_with_a_bad_port_is_never_a_lead(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    opted_in: dict[int, str | None],
    bad: str,
) -> None:
    assert approvals.valid_session_url(LEAD) and not approvals.valid_session_url(bad)
    body = f"{EVIDENCE}\nImpl: {IMPL} · Session: {bad}\n"
    assert approvals.impl_parts(tracked(body))[1] is None  # one validator: `Impl:` refuses it too
    mismatched = (note(f"Owner: {OTHER}\n"),)  # the field holds LEAD, the owner OTHER
    for point in ("session", "merge"):
        code, out = run(monkeypatch, capsys, point, tracked(body, comments=mismatched), issue())
        assert code == 1, out


def test_f11_session_link_a_malformed_active_handover_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    opted_in: dict[int, str | None],
) -> None:
    for session in (f"https://host:bad/c/{'3' * 32}", ""):
        handed = swapped(claimed(), claimed(session, "Handover"))
        assert approvals.active_lead(tracked(), [handed]) is None
        owned = (note(f"Owner: {LEAD}\n"),)  # the valid `Impl:` session must not stand in
        for point in ("session", "merge"):
            code, out = run(monkeypatch, capsys, point, tracked(comments=owned), handed)
            assert code == 1 and "no active lead" in out, out


# the pass-3 review's fixes (#4287): a closing issue closed otherwise still needs tracking on an open PR, a person who
# assigns themselves after an early claim is never the loop's to unassign, one validator picks the env link, and a
# closed issue's handover leads no one


def closed_untracked() -> dict[str, Any]:
    found = approved(2, "area:web", "kind:bug")
    found["state"] = "CLOSED"
    return held(found, events=(labelled("ann"),))


@pytest.mark.parametrize("point", ["session", "merge"])
def test_f12_an_untracked_closed_closing_issue_on_an_open_pr_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    opted_in: dict[int, str | None],
    point: str,
) -> None:
    opted_in[2] = None
    code, out = run(monkeypatch, capsys, point, tracked(), issue(), closed_untracked())
    assert code == 1 and "#2: has no active claim" in out and "#2: has no assignee" in out, out
    assert "#2: its `Session` field is empty" in out or "#2: its `Session`" in out, out
    # the same under the other real opt-in, and with sessions off
    monkeypatch.setattr(approvals, "session_opted_in", lambda _loop: False)
    code, out = run(monkeypatch, capsys, point, tracked(), issue(), closed_untracked())
    assert code == 1 and "#2: has no active claim" in out, out


def test_f12_a_merged_prs_closed_issues_are_a_historical_check() -> None:
    merged = tracked()
    merged["state"] = "MERGED"
    assert approvals.untracked_closed(merged, closed_untracked())
    assert not approvals.untracked_closed(tracked(), closed_untracked())
    assert not approvals.untracked_closed(tracked(), issue())


def early_issue(*comments: str, owners: tuple[str, ...] = ()) -> dict[str, Any]:
    found = approved(1)
    found["comments"]["nodes"] += [note(body) for body in comments]
    return held(found, *owners, events=(labelled("ann"),))


def test_f13_a_person_who_assigns_themselves_after_an_early_claim_is_kept(
    monkeypatch: pytest.MonkeyPatch, assigned: list[tuple[Any, ...]]
) -> None:
    monkeypatch.setenv("LOOP_SESSION_URL", LEAD)
    early = approvals.fold("Assigned: @ann", details=f"By: claim\nSession: {LEAD}")
    person = early_issue(early, owners=("ann",))
    assert approvals.claim(pull(), [person]) == []
    assert [c for c in assigned if len(c) == 2] == [] and (1, "ann", True) not in assigned
    assert approvals.assigned_by_loop(person, "ann") is False


def test_f13_the_loops_own_assignment_after_an_early_claim_is_recorded_and_released(
    monkeypatch: pytest.MonkeyPatch, assigned: list[tuple[Any, ...]]
) -> None:
    monkeypatch.setenv("LOOP_SESSION_URL", LEAD)
    early = approvals.fold("Assigned: @ann", details=f"By: claim\nSession: {LEAD}")
    assert approvals.claim(pull(), [early_issue(early)]) == []
    written = [c[1] for c in assigned if len(c) == 2]
    assert len(written) == 1 and (1, "ann", True) in assigned
    after = early_issue(early, written[0], owners=("ann",))
    assert approvals.assigned_by_loop(after, "ann") is True
    assert approvals.assigned_by_loop(early_issue(early), "ann") is False


def test_f14_session_link_a_link_the_validator_rejects_is_skipped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in approvals.SESSION_LINK_ENVS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LOOP_SESSION_URL", f"https://host:99999/c/{'1' * 32}")
    monkeypatch.setenv("OMNIGENT_SESSION_URL", OTHER)
    assert approvals.session_link() == OTHER


def test_f15_a_closed_issues_handover_leads_no_one() -> None:
    open_a = issue(comments=(claimed(LEAD),))
    closed_b = issue(comments=(claimed(LEAD), claimed(OTHER, "Handover")))
    closed_b["state"] = "CLOSED"
    assert approvals.handover_session([open_a, closed_b]) is None
    assert approvals.active_lead(tracked(), [open_a, closed_b]) == LEAD


# the pass-5 review's fixes (#4287): a refused base policy refuses `check session` too, and a refused second claim
# record after an early claim leaves nothing assigned


BAD_BASE_POLICIES = {
    "a malformed field id": "loop:\n  session_required: true\n  session_field_id: nope\n",
    "a quoted boolean": "loop:\n  session_required: 'true'\n",
    "a duplicate key": "loop:\n  session_required: true\n  session_required: false\n",
}


@pytest.mark.parametrize("text", BAD_BASE_POLICIES.values(), ids=BAD_BASE_POLICIES.keys())
@pytest.mark.parametrize("flags", [(), ("--json",)])
@pytest.mark.parametrize("point", ["build", "merge", "session"])
def test_json_or_check_run_a_refused_base_policy_refuses_every_check(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    point: str,
    flags: tuple[str, ...],
    text: str,
) -> None:
    """The PR is fine (signature, claim, assignees, no session) and the default branch's policy is valid; only the
    policy of the PR's own base, which `check` reads under `policy_from`, is refused by the parser."""
    in_project(monkeypatch)
    real = approvals.policy_file
    monkeypatch.setattr(
        approvals,
        "policy_file",
        lambda root, name, base: text if base == "main" else real(root, name, base),
    )
    pr = tracked(f"{EVIDENCE}\nImpl: {IMPL}\n")
    pr["closingIssuesReferences"]["nodes"] = [issue()]
    monkeypatch.setattr(approvals, "pull_request", lambda _n: pr)
    monkeypatch.setattr(approvals, "required_checks", lambda _base: {"check"})
    code = approvals.main(["check", point, "7", *flags])
    out = capsys.readouterr().out
    assert code == 1, out
    if flags:
        document = one_document(out)
        assert document["ok"] is False and document["state"] == "refused" and document["exit"] == 1
        assert document["errors"], document


@pytest.mark.parametrize("point", ["session", "merge"])
def test_json_or_check_run_an_absent_base_policy_still_checks_the_universal_rules(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], point: str
) -> None:
    in_project(monkeypatch)
    real = approvals.project
    monkeypatch.setattr(approvals, "project", lambda: (real()[0], None))
    pr = tracked(f"{EVIDENCE}\nImpl: {IMPL}\n")
    pr["closingIssuesReferences"]["nodes"] = [issue()]
    monkeypatch.setattr(approvals, "pull_request", lambda _n: pr)
    monkeypatch.setattr(approvals, "required_checks", lambda _base: {"check"})
    code = approvals.main(["check", point, "7", "--json"])
    document = one_document(capsys.readouterr().out)
    assert code == 0 and document["exit"] == 0 and document["state"] == "allowed", document
    pr["body"] = EVIDENCE  # and a body with no `Impl:` is still refused
    assert approvals.main(["check", point, "7"]) == 1


def test_f16_a_refused_second_claim_record_after_an_early_claim_assigns_no_one(
    monkeypatch: pytest.MonkeyPatch, assigned: list[tuple[Any, ...]]
) -> None:
    monkeypatch.setenv("LOOP_SESSION_URL", LEAD)
    early = approvals.fold("Assigned: @ann", details=f"By: claim\nSession: {LEAD}")

    def refuse(number: int, body: str) -> None:
        raise subprocess.CalledProcessError(1, "gh", stderr="FORBIDDEN")

    monkeypatch.setattr(approvals, "comment", refuse)
    lines = approvals.claim(pull(), [early_issue(early)])
    assert lines and all(isinstance(line, approvals.Fatal) for line in lines)
    assert "FORBIDDEN" in lines[0]
    assert [call for call in assigned if len(call) == 3] == []  # neither the issue nor the PR
