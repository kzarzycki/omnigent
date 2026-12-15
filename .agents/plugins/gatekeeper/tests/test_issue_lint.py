"""issue_lint.py's rules, one or more tests per rule id, with the parser's fence, heading and banner handling and the
Stage 2 seam (#3928). The CLI and the policy are test_approvals_issue_lint.py's."""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "gatekeeper" / "scripts"
_SPEC = importlib.util.spec_from_file_location("issue_lint_under_test", SCRIPTS / "issue_lint.py")
assert _SPEC and _SPEC.loader
lint_mod = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = lint_mod
_SPEC.loader.exec_module(lint_mod)

TITLE = "Add the issue linter to the gate"
LABELS = ("kind:enhancement", "area:gatekeeper", "size:S")
KNOWN = {
    "category": {"kind:bug", "kind:enhancement", "kind:chore", "kind:documentation"},
    "component": {"area:gatekeeper", "area:web"},
    "size": set(lint_mod.SIZES),
}
SECTIONS = {
    "Problem": "The gate reads no spec's shape.",
    "Solution": "Lint it.",
    "Implementation Decisions": "A pure module.",
    "Testing Decisions": "Unit tests.",
    "Acceptance": None,
    "Out of Scope": "- Wiring it into approve spec.",
}
BEFORE = "- The linter flags a missing heading. Check: `uv run pytest gatekeeper/tests/test_issue_lint.py`"
AFTER = "none"


def spec(
    drop: tuple[str, ...] = (),
    before: str = BEFORE,
    after: str | None = AFTER,
    extra: str = "",
    head: str = "",
    **replace: str,
) -> str:
    """A spec body holding every canonical section but those in `drop`, each section's text replaceable by name."""
    parts = [head] if head else []
    for name, text in SECTIONS.items():
        if name in drop:
            continue
        parts.append(f"## {name}")
        if name == "Acceptance":
            if "Before merge" not in drop:
                parts += ["### Before merge", before]
            if after is not None and "After merge" not in drop:
                parts += ["### After merge", after]
        else:
            parts.append(replace.get(name.replace(" ", "_").lower(), text))
    return "\n\n".join(parts) + extra + "\n"


def run(body: str, labels=LABELS, title: str = TITLE, **options):
    return lint_mod.lint(title, body, labels, **options)


def rules(result) -> list[str]:
    return sorted(v.rule for v in result.violations)


def test_a_complete_small_spec_passes_clean() -> None:
    result = run(spec(drop=("Implementation Decisions", "Testing Decisions")), tracker_labels=KNOWN)
    assert result.stage == "spec" and result.ok and result.violations == []


# ---- HYG


def test_hyg_001_a_deny_list_term_in_the_title_or_body_is_an_error(tmp_path, monkeypatch) -> None:
    listed = tmp_path / "deny"
    listed.write_text("acme-internal\n")
    monkeypatch.setenv("LOOP_DENY_LIST", str(listed))
    assert "HYG-001" in rules(run(spec(), title="Fix the acme-internal importer"))
    assert "HYG-001" in rules(run(spec(extra="\n\nSee acme-internal.")))


def test_hyg_001_lets_an_omnigent_session_link_through(tmp_path, monkeypatch) -> None:
    listed = tmp_path / "deny"
    listed.write_text("box.example.ts.net\n")
    monkeypatch.setenv("LOOP_DENY_LIST", str(listed))
    link = "https://box.example.ts.net:6767/c/" + "a" * 32
    assert "HYG-001" not in rules(run(spec(extra=f"\n\nSession: {link}")))


@pytest.mark.parametrize(
    "text",
    [
        "Logs are in /Users/alice/work.",
        "Run it from /home/bob/repo.",
        r"Saved under C:\Users\carol\x.",
        "Reach it at build-01.tail1234.ts.net.",
        "The printer is office.local now.",
        "The host answers on 100.101.5.7.",
    ],
)
def test_hyg_002_flags_local_paths_and_private_hosts_under_public_repo_hygiene(text: str) -> None:
    body = spec(extra=f"\n\n{text}")
    assert "HYG-002" in rules(run(body, policy={"public_repo_hygiene": True}))
    assert "HYG-002" not in rules(run(body))


def test_hyg_002_skips_fenced_examples_session_links_and_placeholders() -> None:
    link = "https://box.tail1234.ts.net:6767/c/" + "b" * 32
    body = spec(
        extra=f"\n\n```\n/home/bob/repo\n```\n\nSession: {link}\n\nPaths such as /Users/... or mise.local.toml, 100.200.1.1."
    )
    assert "HYG-002" not in rules(run(body, policy={"public_repo_hygiene": True}))


@pytest.mark.parametrize(
    "line", ["TODO", "TBD: decide", "<the behaviour the user sees>", "- <...>"]
)
def test_hyg_003_flags_an_unedited_placeholder_line(line: str) -> None:
    assert "HYG-003" in rules(run(spec(solution=line)))


def test_hyg_003_flags_a_required_section_holding_only_a_comment_but_not_a_tag_or_prose() -> None:
    assert "HYG-003" in rules(run(spec(solution="<!-- what changes -->")))
    assert "HYG-003" not in rules(run(spec(solution="Use <br> tags and a TODO list later.")))


# ---- LBL


def test_lbl_001_needs_one_known_kind_and_a_known_area_an_error_in_spec_a_warning_in_intent() -> (
    None
):
    body = spec()
    bad = ("kind:enhancement", "kind:bug", "size:S")
    found = run(body, labels=bad, tracker_labels=KNOWN)
    assert [v.severity for v in found.violations if v.rule == "LBL-001"] == ["error", "error"]
    intent = run(
        "The importer drops rows.", labels=("kind:bug", "area:nowhere"), tracker_labels=KNOWN
    )
    assert intent.stage == "intent" and intent.ok
    assert [v.severity for v in intent.violations if v.rule == "LBL-001"] == ["warning"]
    strict = run(
        "The importer drops rows.", labels=("area:web",), tracker_labels=KNOWN, strict=True
    )
    assert [v.severity for v in strict.violations if v.rule == "LBL-001"] == ["error"]
    assert "LBL-001" not in rules(run(body, labels=("size:S",)))  # no tracker, no label rule


@pytest.mark.parametrize(
    "labels",
    [
        ("kind:bug", "area:web"),
        ("kind:bug", "area:web", "size:S", "size:M"),
        ("kind:bug", "area:web", "size:XL"),
    ],
)
def test_lbl_002_a_spec_needs_one_size_and_xl_only_on_an_epic(labels) -> None:
    assert "LBL-002" in rules(run(spec(), labels=labels, stage="spec"))


def test_lbl_002_lets_an_epic_be_xl() -> None:
    epic = run(spec(), labels=("epic", "kind:enhancement", "area:web", "size:XL"), stage="spec")
    assert "LBL-002" not in rules(epic)


def test_lbl_003_refuses_approved_spec_at_creation_only() -> None:
    labels = LABELS + ("approved:spec",)
    assert "LBL-003" in rules(run(spec(), labels=labels, creating=True))
    assert "LBL-003" not in rules(run(spec(), labels=labels))


# ---- INT


def test_int_001_needs_a_title_of_ten_characters() -> None:
    assert "INT-001" in rules(run(spec(), title="Fix it"))
    assert "INT-001" not in rules(run(spec(), title="Fix the importer"))


def test_int_002_needs_a_body_beyond_a_banner_and_comments() -> None:
    assert "INT-002" in rules(run("> 🤖 AI\n\n<!-- template -->\n", labels=()))
    assert "INT-002" not in rules(run("The importer drops rows.", labels=()))


def test_flaky_and_nightly_red_titles_pass_intent_cleanly() -> None:
    for title in ("Flaky: t", "Nightly red 2026-12-08"):
        found = run("", labels=(), title=title, tracker_labels=KNOWN)
        assert found.stage == "intent" and found.violations == []


# ---- SPEC-001, size tiers, aliases and the parser


def test_spec_001_names_each_missing_heading_of_every_size() -> None:
    found = run(
        spec(drop=("Problem", "Out of Scope", "After merge")),
        labels=("kind:bug", "area:web", "size:XS"),
    )
    assert {v.section for v in found.violations if v.rule == "SPEC-001"} == {
        "Problem",
        "Out of Scope",
        "After merge",
    }


@pytest.mark.parametrize("size", ["size:M", "size:L"])
def test_spec_001_size_m_and_l_also_need_implementation_and_testing_decisions(size: str) -> None:
    body = spec(drop=("Implementation Decisions", "Testing Decisions"))
    found = run(body, labels=("kind:bug", "area:web", size))
    assert {v.section for v in found.violations if v.rule == "SPEC-001"} == {
        "Implementation Decisions",
        "Testing Decisions",
    }
    assert run(body, labels=("kind:bug", "area:web", "size:S")).ok


def test_spec_001_reads_problem_statement_as_problem_and_leaves_optional_sections_optional() -> (
    None
):
    body = spec().replace("## Problem\n", "## Problem Statement\n")
    assert "Problem" in lint_mod.parse_sections(body) and run(body).ok


def test_issue_form_h3_headings_and_flat_merge_headings_are_normalized() -> None:
    form = (
        "### Problem\n\nRows drop.\n\n### Solution\n\nKeep them.\n\n### Out of Scope\n\nnone\n\n"
        f"### Before merge\n\n{BEFORE}\n\n### After merge\n\nnone\n"
    )
    flat = form.replace("### Before merge", "## Before merge").replace(
        "### After merge", "## After merge"
    )
    for body in (form, flat):
        found = run(body)
        assert found.ok, found.violations
        assert {"Problem", "Solution", "Acceptance", "Before merge", "After merge"} <= set(
            found.sections
        )


@pytest.mark.parametrize("fence", ["```", "~~~"])
def test_headings_inside_a_fenced_block_are_no_sections(fence: str) -> None:
    body = f"Context.\n\n{fence}md\n## Acceptance\n### Before merge\n{fence}\n"
    assert lint_mod.parse_sections(body) == {}
    assert run(body, labels=()).stage == "intent"


def test_a_leading_ai_banner_is_stripped_before_the_sections_are_read() -> None:
    body = "> 🤖 AI\n\n" + spec()
    found = run(body)
    assert found.ok and found.sections["Problem"].startswith("The gate")


def test_auto_reads_spec_from_labels_a_spec_comment_or_acceptance_headings() -> None:
    assert run("Rows drop.", labels=()).stage == "intent"
    assert run("Rows drop.", labels=("approved:spec",)).stage == "spec"
    assert run("Rows drop.", labels=("size:S",)).stage == "spec"
    assert run("Rows drop.\n\n## Acceptance\n", labels=()).stage == "spec"
    assert run("Rows drop.", labels=(), comments=["## Spec\n\nx"]).stage == "spec"


def test_a_spec_comment_is_the_spec_linted_and_its_digest() -> None:
    comment = "> 🤖 AI\n## Spec\n\n" + spec()
    found = run("Rows drop.", comments=["an aside", comment, "## Specification notes\n\nno"])
    assert found.spec_source == "comment" and found.ok, found.violations
    assert found.spec_sha256 == lint_mod.sha256(comment)


# ---- SPEC-002 .. SPEC-006


@pytest.mark.parametrize(
    "line",
    [
        "- Rows survive. Check: `mise run test`",
        "- Rows survive: gatekeeper/tests/test_issue_lint.py::test_x",
        "- Rows survive, acceptance/3928/rows.sh",
        "- Rows survive (`web/src/rows.test.ts`).",
        "- Manual: the board shows the row. Evidence: a screenshot in the PR.",
    ],
)
def test_spec_002_accepts_a_bullet_ending_with_a_check_or_a_manual_with_evidence(line: str) -> None:
    assert "SPEC-002" not in rules(run(spec(before=line)))


@pytest.mark.parametrize(
    "line",
    [
        "- Rows survive.",
        "- Check: `mise run test` proves rows survive.",
        "- Manual: look at the board.",
    ],
)
def test_spec_002_refuses_a_bullet_without_a_trailing_check_or_evidence(line: str) -> None:
    assert "SPEC-002" in rules(run(spec(before=line)))


def test_spec_002_needs_one_bullet_unless_documentation_and_can_be_switched_off() -> None:
    assert "SPEC-002" in rules(run(spec(before="none")))
    docs = ("kind:documentation", "area:web", "size:S")
    assert "SPEC-002" not in rules(run(spec(before="none"), labels=docs))
    assert "SPEC-002" not in rules(
        run(spec(before="- Rows survive."), policy={"require_before_merge_checks": False})
    )


@pytest.mark.parametrize("after", ["", "<!-- later -->", "We will see."])
def test_spec_003_after_merge_says_none_or_lists_bullets(after: str) -> None:
    assert "SPEC-003" in rules(run(spec(after=after)))


def test_spec_003_accepts_none_or_bullets_and_can_be_switched_off() -> None:
    assert run(spec(after="None.")).ok
    assert run(spec(after="- Watch the nightly for a week.")).ok
    assert run(spec(drop=("After merge",)), policy={"require_after_merge": False}).ok


def test_spec_004_with_a_signoff_policy_needs_a_signoff_line() -> None:
    assert "SPEC-004" in rules(run(spec(), policy={"require_signoff": True}))
    found = run(spec(extra="\n\nSign-off: owner"), policy={"require_signoff": True})
    assert found.ok and found.signoff == "owner"
    assert "SPEC-004" not in rules(run(spec()))


def test_spec_005_a_row_line_must_match_the_gatekeepers_row_format() -> None:
    assert "SPEC-005" not in rules(run(spec(head="Part of #12 (row importer)")))
    for bad in ("Part of #12 (row)", "Part of 12 (row importer)", "Part of #12(row importer)"):
        assert "SPEC-005" in rules(run(spec(head=bad))), bad
    assert "SPEC-005" not in rules(run(spec(head="Part of #12")))


def test_spec_006_warns_when_every_bullet_cites_one_meta_check() -> None:
    same = "\n".join(f"- Part {n} holds. Check: `mise run check-fast`" for n in (1, 2))
    found = run(spec(before=same))
    assert found.ok and [v.severity for v in found.violations if v.rule == "SPEC-006"] == [
        "warning"
    ]
    docs = ("kind:documentation", "area:web", "size:S")
    assert "SPEC-006" not in rules(run(spec(before=same), labels=docs))
    single = same.split("\n")[0]
    assert "SPEC-006" not in rules(run(spec(before=single)))


def test_spec_006_leaves_one_behaviour_test_cited_by_every_bullet_alone() -> None:
    same = "\n".join(
        f"- Part {n} holds. Check: `uv run pytest tests/test_import.py`" for n in (1, 2)
    )
    found = run(spec(before=same))
    assert found.ok and "SPEC-006" not in rules(found)


# ---- exemptions


def test_a_wayfinder_item_is_exempt_from_every_rule() -> None:
    found = run("", labels=("wayfinder:map",), title="x")
    assert found.exempt == "wayfinder:map" and found.violations == []


def test_exempt_kinds_and_labels_from_the_policy() -> None:
    assert (
        run("", labels=("kind:chore",), title="x", policy={"exempt_kinds": ["chore"]}).exempt
        == "kind:chore"
    )
    assert run("", labels=("bot",), title="x", policy={"exempt_labels": ["bot"]}).exempt == "bot"


def test_an_epic_is_held_to_its_own_profile() -> None:
    labels = ("epic", "kind:enhancement", "area:web")
    epic = "## Problem\n\nRows drop.\n\n## Outcome\n\nThey stay.\n"
    assert run(epic, labels=labels, stage="spec").ok
    found = run("## Problem\n\nRows drop.\n", labels=("epic",), stage="spec")
    assert rules(found) == ["LBL-001", "LBL-001", "SPEC-001"]


# ---- the Stage 2 seam


def test_payload_is_the_schema_version_1_contract() -> None:
    found = run(spec(extra="\n\nSign-off: none"))
    data = json.loads(json.dumps(lint_mod.payload(found, 7)))
    assert set(data) == {
        "schema_version",
        "item",
        "stage",
        "spec_source",
        "spec_sha256",
        "labels",
        "sections",
        "signoff",
        "ok",
        "exempt",
        "violations",
    }
    assert data["schema_version"] == 1 and data["item"] == 7 and data["signoff"] == "none"
    assert data["spec_sha256"] == lint_mod.sha256(spec(extra="\n\nSign-off: none"))
    assert data["sections"]["Solution"] == "Lint it."


def test_spec_sha256_is_the_digest_texted_names_the_spec_by() -> None:
    from test_approvals import approvals

    body = spec().replace("\n", "\r\n")
    found = run(body)
    assert "sha256 " + found.spec_sha256 == approvals.texted({"body": body})


def test_spec_verdict_round_trips_through_its_folded_record() -> None:
    digest = "c" * 64
    body = lint_mod.format_spec_verdict(
        "codex", 2, digest, "satisfied", ["Problem is vague"], "Two findings."
    )
    assert "<details>" in body
    assert lint_mod.parse_spec_verdict("> 🤖 AI\n" + body) == {
        "verifier": "codex",
        "pass": 2,
        "spec_sha256": digest,
        "verdict": "satisfied",
        "findings": ["Problem is vague"],
    }
    assert lint_mod.parse_spec_verdict(body.replace("Spec: sha256", "Spec: md5")) is None
    assert lint_mod.parse_spec_verdict("Verifier (codex), pass 2") is None
    with pytest.raises(ValueError):
        lint_mod.format_spec_verdict("codex", 1, "short", "satisfied")


def test_the_sticky_comment_carries_its_marker_and_every_violation_folded() -> None:
    found = run(spec(drop=("Problem",)))
    body = lint_mod.format_comment(found)
    assert lint_mod.is_sticky(body) and "1 error(s)" in body
    assert "SPEC-001" in lint_mod.folding.machine(body)
    clean = lint_mod.format_comment(run(spec()))
    assert "passed" in clean and f"Spec: sha256 {run(spec()).spec_sha256}" in clean


def test_row_and_signoff_patterns_are_the_gatekeepers() -> None:
    from test_approvals import approvals

    # the gatekeeper reads the linter's own (one owner, so they never drift)
    assert (
        approvals.ROW is approvals.issue_lint.ROW
        and approvals.SIGNOFF is approvals.issue_lint.SIGNOFF
    )
    assert lint_mod.ROW.pattern == approvals.ROW.pattern
    assert lint_mod.SIGNOFF.pattern == approvals.SIGNOFF.pattern


def test_the_module_imports_no_tracker() -> None:
    source = (SCRIPTS / "issue_lint.py").read_text()
    imports = re.findall(r"^(?:import|from) (\S+)", source, re.MULTILINE)
    assert set(imports) <= {
        "__future__",
        "collections.abc",
        "hashlib",
        "importlib.util",
        "re",
        "sys",
        "dataclasses",
        "pathlib",
        "types",
        "typing",
    }
    assert sorted(re.findall(r'_sibling\("(\w+)"\)', source)) == ["denylist", "folding"]


# ---- fix round 1


def test_lbl_001_refuses_a_kind_the_tracker_does_not_know() -> None:
    found = run(spec(), labels=("kind:unknown", "area:web", "size:S"), tracker_labels=KNOWN)
    assert [v.message for v in found.violations if v.rule == "LBL-001"] == [
        ".gatekeeper.yml's `tracker:` knows no label kind:unknown"
    ]


@pytest.mark.parametrize(
    "labels, policy",
    [
        (("kind:documentation", "area:web", "size:S"), {}),
        (LABELS, {"require_before_merge_checks": False}),
    ],
)
@pytest.mark.parametrize("before", ["", "<!-- the checks -->"])
def test_hyg_003_flags_an_empty_before_merge_even_where_spec_002_is_waived(
    labels, policy, before: str
) -> None:
    found = run(spec(before=before), labels=labels, policy=policy)
    assert "SPEC-002" not in rules(found)
    assert [v.section for v in found.violations if v.rule == "HYG-003"] == ["Before merge"]


def test_an_epic_with_an_empty_before_merge_stays_on_its_profile() -> None:
    epic = "## Problem\n\nRows drop.\n\n## Outcome\n\nThey stay.\n\n### Before merge\n\n"
    assert run(epic, labels=("epic", "kind:enhancement", "area:web"), stage="spec").ok


def test_spec_002_reads_a_bolded_check() -> None:
    found = run(spec(before="- Rows survive. **Check:** `mise run check-fast`"))
    assert "SPEC-002" not in rules(found)


def test_the_sticky_comment_never_names_a_deny_list_term(tmp_path, monkeypatch) -> None:
    listed = tmp_path / "deny"
    listed.write_text("acme-internal\n")
    monkeypatch.setenv("LOOP_DENY_LIST", str(listed))
    spec_note = "## Spec\n\n" + spec(extra="\n\nSee acme-internal.")
    found = run(
        "acme-internal rows drop.",
        title="Fix the acme-internal importer",
        comments=[spec_note],
    )
    assert [v.message.split(":")[0] for v in found.violations if v.rule == "HYG-001"] == [
        "the title",
        "the body",
        "the spec comment",
    ]
    assert any("acme-internal" in line for line in lint_mod.report_lines(found))
    body = lint_mod.format_comment(found)
    lint_mod.denylist.check(body)
    assert "acme-internal" not in body and "deny list (redacted)" in body


@pytest.mark.parametrize(
    "secret",
    [
        "/home/alice/run.log",
        "build-01.tail1234.ts.net",
        "office.local",
        "100.101.5.7",
        r"C:\Users\carol\x",
    ],
)
def test_the_sticky_comment_never_echoes_a_private_path_or_host(secret: str) -> None:
    found = run(
        spec(extra=f"\n\nSee {secret} now.", before=f"- Rows survive near {secret}."),
        policy={"public_repo_hygiene": True},
    )
    assert "HYG-002" in rules(found) and any(
        secret in line for line in lint_mod.report_lines(found)
    )
    body = lint_mod.format_comment(found)
    assert secret not in body and "(redacted)" in body


def test_a_label_naming_a_listed_term_leaves_the_comment_its_rule_ids(
    tmp_path, monkeypatch
) -> None:
    listed = tmp_path / "deny"
    listed.write_text("acme\n")
    monkeypatch.setenv("LOOP_DENY_LIST", str(listed))
    found = run(spec(), labels=("kind:bug", "area:acme"), tracker_labels=KNOWN)
    body = lint_mod.format_comment(found)
    lint_mod.denylist.check(body)
    assert "- error LBL-001" in body


@pytest.mark.parametrize(
    "comment",
    ["> 🤖 AI\r\n## Spec\r\n\r\n", "> 🤖 AI (agent)\n## Spec\n\n", "## Spec\r\n\r\n"],
)
def test_a_crlf_or_extended_banner_spec_comment_is_the_one_spec_holder_reads(comment: str) -> None:
    from test_approvals import approvals, issue

    text = comment + spec().replace("\n", "\r\n" if "\r" in comment else "\n")
    found = run("Tool-owned body.", comments=["aside", text])
    assert found.spec_source == "comment" and found.ok, found.violations
    holder = approvals.spec_holder(issue(9, body="Tool-owned body.", comments=("aside", text)))
    assert holder["body"] == text
    assert "sha256 " + found.spec_sha256 == approvals.texted(holder)


def test_spec_002_reads_a_check_bolded_before_its_colon() -> None:
    """`**Check**:`, the colon outside the bold, reads as `**Check:**` does, as MANUAL and EVIDENCE already read it."""
    found = run(spec(before="- Rows survive. **Check**: `uv run pytest tests/test_import.py`"))
    assert "SPEC-002" not in rules(found)
    assert lint_mod.check_target("- Rows survive. **Check**: `mise run e2e`") == (
        "**Check**: `mise run e2e`"
    )


@pytest.mark.parametrize(
    ("rule", "body", "raw"),
    [
        ("HYG-003", spec(extra="\n\nTODO name the secret-widget exporter"), "secret-widget"),
        ("SPEC-005", spec(head="Part of #12 (row secret-widget"), "secret-widget"),
        (
            "SPEC-006",
            spec(
                before="\n".join(
                    f"- Part {n} holds. Check: `mise run lint-secret-widget`" for n in (1, 2)
                )
            ),
            "lint-secret-widget",
        ),
    ],
    ids=["placeholder", "row-line", "check-target"],
)
def test_the_sticky_comment_redacts_the_quoted_text_of_the_item(
    rule: str, body: str, raw: str
) -> None:
    """A message quoting the item (a placeholder line, a malformed row line, a check target) says it locally only:
    the sticky comment carries its public form, which quotes nothing of the item."""
    found = run(body)
    assert rule in rules(found)
    assert any(raw in line and rule in line for line in lint_mod.report_lines(found))
    shown = lint_mod.format_comment(found)
    assert rule in shown and raw not in shown
