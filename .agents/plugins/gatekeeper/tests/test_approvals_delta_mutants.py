"""A delta pass mutates only the mutants the previous pass's findings listed (R2), and the brief counts how often a
finding has come back and prints the design-note requirement for one reported twice (R4); #3032 of #3029."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from approvals_harness import BASE, HEAD, approvals, pull
from test_approvals import LOOP, verdict_on

CRITERIA = "- A retry never double-charges: Before merge line 1, its check."


def delta(findings: str, verdict: str, extra: str = "") -> str:
    return (
        "Verifier: claude, pass 3\n\n## Criteria\n\n"
        f"{CRITERIA}\n\n## Correctness\n\n{findings}\n{extra}Head: {HEAD}\nVERDICT: {verdict}\n"
        "SATISFIED: no\nRisk: low — a test fixture\n"
    )


def survivor(mutant: str, severity: str = "major") -> str:
    return f"### F1 ({severity}) app.py:3: a surviving mutant\n\nIt survives.\nMutant: {mutant}\nBreaks: Acceptance line 1\nOrigin: new\n"


PRIOR = "Verifier: claude, pass 2\n\n## Correctness\n\n### F1 (major) app.py:3: x\n\nMutants: `a > b` -> `a >= b`; drop the guard\n"


def test_a_major_whose_mutant_is_not_on_the_prior_reports_list_is_flagged_and_a_listed_one_is_not(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    prior, report = tmp_path / "prior.md", tmp_path / "report.md"
    prior.write_text(PRIOR)
    report.write_text(delta(survivor("drop the guard"), "0 blocker, 1 major, 0 minor"))
    assert approvals.main(["report", str(report), "--prior", str(prior)]) == 0
    report.write_text(delta(survivor("rename the helper"), "0 blocker, 1 major, 0 minor"))
    assert approvals.main(["report", str(report), "--prior", str(prior)]) == 1
    out = capsys.readouterr().out
    assert "names the mutant `rename the helper`" in out and "a new survivor is a minor" in out
    # a new survivor written as a minor, and a report with no prior to compare, are read as before
    report.write_text(delta(survivor("rename the helper", "minor"), "0 blocker, 0 major, 1 minor"))
    assert approvals.main(["report", str(report), "--prior", str(prior)]) == 0
    report.write_text(delta(survivor("rename the helper"), "0 blocker, 1 major, 0 minor"))
    assert approvals.main(["report", str(report)]) == 0


def test_the_mutants_a_finding_lists_are_read_from_its_mutants_lines() -> None:
    assert approvals.mutants_listed([PRIOR, "no list here", "Mutants: x"]) == [
        "`a > b` -> `a >= b`",
        "drop the guard",
        "x",
    ]


def finding(pass_: int, name: str, title: str, extra: str = "") -> dict[str, Any]:
    return {
        "body": f"**Verifier (codex), pass {pass_} · {name}** (major): {title}\n\nit fails\n{extra}"
    }


def briefed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    notes: list[dict[str, Any]],
) -> str:
    monkeypatch.chdir(tmp_path)
    earlier = "c" * 40
    reviews = tuple(verdict_on(earlier, heading=f"Verifier (codex), pass {n}") for n in (1, 2))
    pr = pull(body="Closes #12.\nSpec deviations: none\n", reviews=reviews)
    pr["reviewThreads"] = {
        "totalCount": 1,
        "nodes": [{"isResolved": False, "comments": {"nodes": notes}}],
    }
    monkeypatch.setattr(approvals, "pull_request", lambda _n: pr)
    monkeypatch.setattr(approvals, "merge_base", lambda base, head: BASE)
    monkeypatch.setattr(approvals, "project", lambda: (None, LOOP))
    assert approvals.main(["brief", "7"]) == 0
    return capsys.readouterr().out


def test_the_brief_carries_the_prior_findings_mutants_to_kill(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = briefed(
        monkeypatch,
        tmp_path,
        capsys,
        [finding(2, "F1", "a gap", "Mutants: drop the guard; flip the sign\n")],
    )
    assert "- Mutants to kill, pass 2: drop the guard; flip the sign\n" in out


def test_a_finding_reported_twice_prints_the_design_note_requirement_with_its_repeat_count(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    notes = [
        finding(1, "F1", "a lock is taken twice"),
        finding(2, "F1", "A lock is taken twice"),
        finding(2, "F2", "a new gap", "Origin: new\n"),
    ]
    out = briefed(monkeypatch, tmp_path, capsys, notes)
    assert "Repeat count: 2" in out and "Repeat count: 1" in out
    assert "- Repeated findings: F1 (reported 2 times). The fix needs one design note" in out
    assert "or the lead's `Cap:` exit" in out
    # linked by the origin line when the title was reworded
    notes[1] = finding(2, "F1", "the lock again", "Origin: prior F1 not fixed\n")
    assert "- Repeated findings: F1 (reported 2 times)" in briefed(
        monkeypatch, tmp_path, capsys, notes
    )


def test_a_brief_with_no_repeated_finding_prints_no_design_note_requirement(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = briefed(monkeypatch, tmp_path, capsys, [finding(2, "F1", "only once")])
    assert "Repeated findings" not in out and "Repeat count: 1" in out


def test_verdict_checks_a_delta_pass_s_mutants_against_the_posted_previous_findings(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pr = pull(
        body="Closes #12.\nSpec deviations: none\n",
        reviews=(verdict_on("c" * 40, heading="Verifier (codex), pass 2"),),
    )
    pr["reviewThreads"] = {
        "totalCount": 1,
        "nodes": [
            {
                "isResolved": False,
                "comments": {"nodes": [finding(2, "F1", "a gap", "Mutants: drop the guard\n")]},
            }
        ],
    }
    posted: list[Any] = []
    monkeypatch.setattr(approvals, "pull_request", lambda _n: pr)
    monkeypatch.setattr(approvals, "diff_lines", lambda _base, _head: {"app.py": [3]})
    monkeypatch.setattr(approvals, "post_review", lambda n, review: posted.append(review))
    monkeypatch.setattr(approvals, "hand_over", lambda _n: None)
    report = tmp_path / "report.md"
    report.write_text(delta(survivor("rename the helper"), "0 blocker, 1 major, 0 minor"))
    assert approvals.main(["verdict", "7", str(report)]) == 1
    assert "a new survivor is a minor" in capsys.readouterr().out and not posted
    report.write_text(delta(survivor("drop the guard"), "0 blocker, 1 major, 0 minor"))
    assert approvals.main(["verdict", "7", str(report)]) == 0 and posted


def test_outside_the_diff_findings_keep_their_body_for_mutants_and_repeats(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    earlier = "c" * 40
    pass1 = verdict_on(earlier, heading="Verifier (codex), pass 1")
    pass1["body"] = approvals.fold(
        "Verifier (codex), pass 1 on ccccccc.",
        "VERDICT: 0 blocker, 1 major, 0 minor\nSATISFIED: no\nRisk: low — test",
        "## Criteria\n\n- R2\n\n"
        "- **Verifier (codex), pass 1 · F1** (major): a gap, at `other.py:10`, a file outside the diff\n\n"
        "It fails.\nMutants: drop the guard\n",
    )
    pass2 = verdict_on(earlier, heading="Verifier (codex), pass 2")
    pass2["body"] = approvals.fold(
        "Verifier (codex), pass 2 on ccccccc.",
        "VERDICT: 0 blocker, 2 major, 0 minor\nSATISFIED: no\nRisk: low — test",
        "## Criteria\n\n- R2\n\n"
        "- **Verifier (codex), pass 2 · F1** (major): still broken, at `other.py:12`, a file outside the diff\n\n"
        "Still fails.\nOrigin: prior F1 not fixed\nMutants: drop the guard\n\n"
        "- **Verifier (codex), pass 2 · F2** (major): a gap, at `other.py:20`, a file outside the diff\n\n"
        "Same title.\n\n"
        "Accepted on evidence: line — log\n",
    )
    pr = pull(body="Closes #12.\nSpec deviations: none\n", reviews=(pass1, pass2))
    prior = approvals.previous_findings(pr, 2)
    assert len(prior) == 2
    assert "Mutants: drop the guard" in prior[0] and "Origin: prior F1 not fixed" in prior[0]
    assert "Accepted on evidence:" not in prior[1] and "</details>" not in prior[1]
    assert approvals.mutants_listed(prior) == ["drop the guard"]

    monkeypatch.setattr(approvals, "pull_request", lambda _n: pr)
    monkeypatch.setattr(approvals, "merge_base", lambda base, head: BASE)
    monkeypatch.setattr(approvals, "project", lambda: (None, LOOP))
    assert approvals.main(["brief", "7"]) == 0
    out = capsys.readouterr().out
    assert "- Mutants to kill, pass 2: drop the guard\n" in out
    assert "F1 (reported 2 times)" in out and "F2 (reported 2 times)" in out

    posted: list[Any] = []
    monkeypatch.setattr(approvals, "diff_lines", lambda _base, _head: {"app.py": [3]})
    monkeypatch.setattr(approvals, "post_review", lambda n, review: posted.append(review))
    monkeypatch.setattr(approvals, "hand_over", lambda _n: None)
    report = tmp_path / "report.md"
    report.write_text(delta(survivor("drop the guard"), "0 blocker, 1 major, 0 minor"))
    assert approvals.main(["verdict", "7", str(report)]) == 0 and posted


def test_mutants_normalisation_preserves_inline_backticks_and_ignores_code_fences(
    tmp_path: Path,
) -> None:
    text = (
        "Mutants: `a > b` -> `a >= b`; `foo` -> bar; ` drop the guard `\n"
        "```\nMutants: fenced mutant\n```\n"
        "~~~\nMutants: tilde mutant\n~~~\n"
    )
    listed = approvals.mutants_listed([text])
    assert listed == ["`a > b` -> `a >= b`", "`foo` -> bar", "drop the guard"]

    prior, report = tmp_path / "prior.md", tmp_path / "report.md"
    prior.write_text(
        "Verifier: claude, pass 2\n\n## Correctness\n\n### F1 (major) app.py:3: x\n\n"
        "Mutants: `a > b` -> `a >= b`; ` drop the guard `\n"
    )
    # wrapping backticks with inner whitespace and inline backticks match on both sides
    for name in ("` drop the guard `", "drop the guard", "`a > b` -> `a >= b`"):
        report.write_text(delta(survivor(name), "0 blocker, 1 major, 0 minor"))
        assert approvals.main(["report", str(report), "--prior", str(prior)]) == 0
    # a Mutant: line inside a fenced code block does not trigger refusal
    fenced_finding = (
        "### F1 (major) app.py:3: real finding\n\n"
        "Example:\n```\nMutant: not listed\n```\n~~~\nMutant: also not listed\n~~~\n"
        "Mutant: ` drop the guard `\nBreaks: Acceptance line 1\nOrigin: new\n"
    )
    report.write_text(delta(fenced_finding, "0 blocker, 1 major, 0 minor"))
    assert approvals.main(["report", str(report), "--prior", str(prior)]) == 0


def review_pull(body: str) -> dict[str, Any]:
    return {"reviews": {"nodes": [{"body": body}]}, "reviewThreads": {"nodes": []}}


def bullet(n: int, text: str = "gap") -> str:
    return f"- **Verifier (codex), pass 1 · F{n}** (major): {text}"


def test_an_unclosed_fence_in_a_finding_quotes_nothing_so_the_next_finding_stays_apart() -> None:
    body = "\n".join([bullet(1), "```py", "broken()", "", bullet(2), "Mutants: drop the guard"])
    found = approvals.previous_findings(review_pull(body), 1)
    assert len(found) == 2 and "F2" in found[1] and "Mutants: drop the guard" in found[1]
    assert approvals.mutants_listed(found) == ["drop the guard"]


def test_a_closed_fence_in_a_finding_hides_a_finding_shaped_line() -> None:
    body = "\n".join([bullet(1), "```", bullet(2, "quoted"), "```", "tail", bullet(3)])
    found = approvals.previous_findings(review_pull(body), 1)
    assert len(found) == 2 and "F2" in found[0] and "tail" in found[0] and "F3" in found[1]


def test_details_close_ends_a_finding_in_the_review_body() -> None:
    body = "\n".join([bullet(1), "It fails.", "</details>", "Not a finding line."])
    found = approvals.previous_findings(review_pull(body), 1)
    assert len(found) == 1 and "It fails." in found[0] and "Not a finding line" not in found[0]


def test_an_unclosed_fence_hides_no_mutant_line_from_check_mutants(tmp_path: Path) -> None:
    body = "It fails.\n```\nMutant: rename the helper\n"
    with pytest.raises(approvals.Refused, match="a new survivor is a minor"):
        approvals.check_mutants(
            tmp_path / "r.md", [("F1", "major", "app.py", "3", "a gap", body)], ["drop the guard"]
        )
    assert approvals.mutants_listed(["Mutants: a\n```\nMutants: b"]) == ["a", "b"]
    assert approvals.mutants_listed(["```\nMutants: a\n```\nMutants: b"]) == ["b"]


@pytest.mark.parametrize(
    "caught_by",
    [
        "repro",
        "REPRO",
        "`repro`",
        "test",
        "acceptance",
        "proof",
        "repro, mutation",
        "repro; mutation",
        "mutation + test",
        "mutation / acceptance",
        "repro tmp/loop/r.sh",
        "mutation, repro tmp/loop/r.sh",
    ],
)
@pytest.mark.parametrize("severity", ["major", "blocker"])
def test_a_reproduced_finding_with_an_unlisted_mutant_is_allowed_on_a_delta_pass(
    tmp_path: Path, caught_by: str, severity: str
) -> None:
    """Real bugs proved by a failing test or reproduction are allowed as major/blocker even when
    the finding also names a new mutant not listed on the previous pass (#3616)."""
    prior, report = tmp_path / "prior.md", tmp_path / "report.md"
    prior.write_text(PRIOR)
    finding_md = (
        f"### F1 ({severity}) app.py:3: real functional bug\n\n"
        f"Reproduced on a failing test.\nCaught by: {caught_by}\n"
        "Mutant: rename the helper\nBreaks: Acceptance line 1\nOrigin: new\n"
    )
    verdict_counts = (
        "1 blocker, 0 major, 0 minor" if severity == "blocker" else "0 blocker, 1 major, 0 minor"
    )
    report.write_text(delta(finding_md, verdict_counts))
    assert approvals.main(["report", str(report), "--prior", str(prior)]) == 0


@pytest.mark.parametrize(
    "extra",
    [
        "",
        "Caught by: mutation\n",
        "Caught by: review\n",
        "Caught by: mutation (no repro)\n",
        "```\nCaught by: repro\n```\n",
        "~~~\nCaught by: acceptance\n~~~\n",
    ],
)
def test_an_unreproduced_finding_with_an_unlisted_mutant_is_still_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], extra: str
) -> None:
    """Mutation-only, review-only, parenthetical prose, fenced, or unsourced findings with an
    unlisted Mutant: line are still refused as 'a new survivor is a minor' (#3616)."""
    prior, report = tmp_path / "prior.md", tmp_path / "report.md"
    prior.write_text(PRIOR)
    finding_md = (
        "### F1 (major) app.py:3: surviving mutant\n\n"
        f"It survives.\n{extra}Mutant: rename the helper\nBreaks: Acceptance line 1\nOrigin: new\n"
    )
    report.write_text(delta(finding_md, "0 blocker, 1 major, 0 minor"))
    assert approvals.main(["report", str(report), "--prior", str(prior)]) == 1
    assert "a new survivor is a minor" in capsys.readouterr().out


def test_verdict_allows_a_reproduced_major_with_unlisted_mutant_but_still_refuses_a_sibling_survivor(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Exemption is per-finding: a reproduced F1 passes `approvals.py verdict`, while an
    un-reproduced F2 in the same report is still refused (#3616)."""
    pr = pull(
        body="Closes #12.\nSpec deviations: none\n",
        reviews=(verdict_on("c" * 40, heading="Verifier (codex), pass 2"),),
    )
    pr["reviewThreads"] = {
        "totalCount": 1,
        "nodes": [
            {
                "isResolved": False,
                "comments": {"nodes": [finding(2, "F1", "a gap", "Mutants: drop the guard\n")]},
            }
        ],
    }
    posted: list[Any] = []
    monkeypatch.setattr(approvals, "pull_request", lambda _n: pr)
    monkeypatch.setattr(approvals, "diff_lines", lambda _base, _head: {"app.py": [3]})
    monkeypatch.setattr(approvals, "post_review", lambda n, review: posted.append(review))
    monkeypatch.setattr(approvals, "hand_over", lambda _n: None)

    reproduced_f1 = (
        "### F1 (major) app.py:3: real bug\n\n"
        "Fails repro.\nCaught by: repro\nMutant: brand new mutant\n"
        "Breaks: Acceptance line 1\nOrigin: new\n"
    )
    survivor_f2 = (
        "### F2 (major) app.py:3: un-reproduced survivor\n\n"
        "Survives.\nCaught by: mutation\nMutant: another unlisted mutant\n"
        "Breaks: Acceptance line 1\nOrigin: new\n"
    )
    report = tmp_path / "report.md"
    report.write_text(delta(reproduced_f1, "0 blocker, 1 major, 0 minor"))
    assert approvals.main(["verdict", "7", str(report)]) == 0 and len(posted) == 1

    posted.clear()
    report.write_text(delta(f"{reproduced_f1}\n{survivor_f2}", "0 blocker, 2 major, 0 minor"))
    assert approvals.main(["verdict", "7", str(report)]) == 1
    out = capsys.readouterr().out
    assert "F2 names the mutant `another unlisted mutant`" in out and not posted


def test_lowercase_caught_by_prefix_is_recognized_on_delta_pass(tmp_path: Path) -> None:
    """Lowercase `caught by:` prefix is accepted by `_reproduced_finding` (#3627)."""
    prior, report = tmp_path / "prior.md", tmp_path / "report.md"
    prior.write_text(PRIOR)
    finding_md = (
        "### F1 (major) app.py:3: real functional bug\n\n"
        "Reproduced.\ncaught by: repro tmp/loop/r.sh\n"
        "Mutant: rename the helper\nBreaks: Acceptance line 1\nOrigin: new\n"
    )
    report.write_text(delta(finding_md, "0 blocker, 1 major, 0 minor"))
    assert approvals.main(["report", str(report), "--prior", str(prior)]) == 0
