"""#4038 acceptance: `gatekeeper.py check merge` under `verifier.same_family: when_unavailable` reads the verdict's
`Harnesses:` record, the launcher's record of every candidate of the loop config's `agents.verifier` (harness, then
fallback) at verifier start, and lands a same-family verdict only when every candidate of another (or an unknown) model
family was unavailable. agy's family is its model's: `agy/gemini-*` is Gemini's, `agy/claude-*` Claude's, a bare
`agy` unknown. The record is read from the launcher's `<report>.harnesses` file and the review's visible closing block,
never from verifier-written text; the host config's `verifier_routes` is no longer read."""

from __future__ import annotations

from pathlib import Path

import pytest
from approvals_harness import (
    HEAD,
    add,
    approvals,
    approved,
    lands,  # noqa: F401
    loop_md,
    pull,
    verdict_on,
    writers,  # noqa: F401
)
from test_approvals_same_family import SAME, with_setting

WHEN = "same_family: when_unavailable\n"
CLAUDE_AUTHOR = "## Evidence\n\nlog line\n\nImpl: cc/sonnet-5.5/high · Session: https://x/c/1\n"
GEMINI_AUTHOR = (
    "## Evidence\n\nlog line\n\nImpl: agy/gemini-4-neon-high/high · Session: https://x/c/1\n"
)


@pytest.mark.parametrize("risk", ["low", "high — touches policy"])
def test_lands_a_same_family_verdict_when_every_other_family_candidate_was_unavailable(
    monkeypatch: pytest.MonkeyPatch, risk: str
) -> None:
    record = (
        "codex/m-codex=unavailable (usage limit, resets 2026-12-01 06:00Z);"
        " agy/gemini-4-neon-high=unavailable (no agy on this host: needs --host); claude/m-claude=selected"
    )
    assert with_setting(WHEN, SAME, risk, monkeypatch, CLAUDE_AUTHOR, record) == []


def test_refuses_when_agy_on_a_gemini_model_was_available(monkeypatch: pytest.MonkeyPatch) -> None:
    record = "codex=unavailable (usage limit); agy/gemini-4-neon-high=available; claude=selected"
    found = with_setting(WHEN, SAME, "low", monkeypatch, CLAUDE_AUTHOR, record)
    assert len(found) == 1
    assert "when_unavailable" in found[0] and "agy/gemini-4-neon-high" in found[0]
    assert "--harness agy" in found[0]


def test_refuses_when_codex_was_available(monkeypatch: pytest.MonkeyPatch) -> None:
    record = "codex=available; agy/gemini-4-neon-high=unavailable (usage limit); claude=selected"
    found = with_setting(WHEN, SAME, "high — risk", monkeypatch, CLAUDE_AUTHOR, record)
    assert len(found) == 1 and "codex" in found[0]


def test_an_available_candidate_of_the_authors_own_family_does_not_hold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # agy serving a Claude model is the author's family: it being available is no other-family verifier
    record = "codex=unavailable (login); agy/claude-sonnet-5-5=available; claude-cloud=available; claude=selected"
    assert with_setting(WHEN, SAME, "low", monkeypatch, CLAUDE_AUTHOR, record) == []


def test_a_bare_agy_candidate_is_of_unknown_family_and_holds_while_available(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record = "codex=unavailable (login); agy=available; claude=selected"
    found = with_setting(WHEN, SAME, "low", monkeypatch, CLAUDE_AUTHOR, record)
    assert len(found) == 1 and "agy" in found[0]
    record = "codex=unavailable (login); agy=unavailable (usage limit); claude=selected"
    assert with_setting(WHEN, SAME, "low", monkeypatch, CLAUDE_AUTHOR, record) == []


def test_a_gemini_authored_pr_verified_by_agy_gemini_lands_only_when_codex_and_claude_were_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    family = "agy/gemini-4-hydrogen-medium/med"
    good = "codex=unavailable (usage limit); claude=unavailable (login); agy/gemini-4-hydrogen-medium=selected"
    assert (
        with_setting(WHEN, family, "high — touches policy", monkeypatch, GEMINI_AUTHOR, good) == []
    )
    bad = "codex=available; claude=unavailable (login); agy/gemini-4-hydrogen-medium=selected"
    found = with_setting(WHEN, family, "low", monkeypatch, GEMINI_AUTHOR, bad)
    assert len(found) == 1 and "codex" in found[0]


def test_refuses_without_a_harnesses_record_and_ignores_the_old_routes_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    found = with_setting(WHEN, SAME, "low", monkeypatch, CLAUDE_AUTHOR)
    assert len(found) == 1 and "Harnesses:" in found[0]
    # a pre-#4038 `Routes:` line is no availability record
    monkeypatch.setattr(approvals, "writer", lambda _login: False)
    judged = add(
        add(loop_md("spec:\n  auto: true\n"), "risk", "verifier: true\n"), "verifier", WHEN
    )
    heading = f"Verifier ({SAME}), pass 1"
    review = verdict_on(HEAD, "0 blocker, 0 major, 0 minor", heading=heading) | {
        "body": (
            f"{heading} on {HEAD[:7]}.\n\nVERDICT: 0 blocker, 0 major, 0 minor\nSATISFIED: yes\nRisk: low\n"
            "Routes: codex=off; gemini=off; claude=selected\n"
        )
    }
    pr = pull(reviews=(review,), labels=("approved:merge",), body=CLAUDE_AUTHOR)
    refusal = approvals.same_family(
        pr, [approved(1, "kind:bug", "area:web")], judged, approvals.passes(pr)
    )
    assert refusal is not None and "Harnesses:" in refusal


def test_the_host_configs_verifier_routes_is_not_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = approvals.machine_file()  # the harness's own ~/.agents/loop.local.yml
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text("verifier_routes: claude\nverifier_routes_off: [codex, gemini]\n")
    # the record alone decides: codex available holds the pass whatever the host config said
    found = with_setting(
        WHEN, SAME, "low", monkeypatch, CLAUDE_AUTHOR, "codex=available; claude=selected"
    )
    assert len(found) == 1 and "codex" in found[0]
    for gone in (
        "VERIFIER_ROUTES",
        "verifier_routes_config",
        "parse_verifier_routes",
        "route_for_family",
    ):
        assert not hasattr(approvals, gone), gone


@pytest.mark.parametrize(
    ("record", "expected"),
    [
        ("codex=available; codex=unavailable; claude=selected", "duplicate candidate"),
        ("codex=unavailable; claude=selected; bogus entry", "unparseable entry"),
        ("codex=unavailable; ; claude=selected", "empty entry"),
        ("codex=maybe; claude=selected", "unknown state"),
        ("codex=off; claude=selected", "unknown state"),
        ("gemini=unavailable; claude=selected", "unknown harness"),
        ("codex=unavailable; claude=available", "0 candidates are marked `selected`"),
        ("codex=selected; claude=selected", "2 candidates are marked `selected`"),
        ("codex=unavailable; agy/gemini-x=selected", "not the verdict's harness"),
    ],
)
def test_rejects_a_malformed_duplicate_or_unselected_record(
    monkeypatch: pytest.MonkeyPatch, record: str, expected: str
) -> None:
    found = with_setting(WHEN, SAME, "high — policy", monkeypatch, CLAUDE_AUTHOR, record)
    assert len(found) == 1 and expected in found[0], found


def test_every_verdict_of_the_pass_must_carry_a_record_showing_none_available(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(approvals, "writer", lambda _login: False)
    judged = add(
        add(loop_md("spec:\n  auto: true\n"), "risk", "verifier: true\n"), "verifier", WHEN
    )

    def review(family: str, line: str) -> dict[str, object]:
        heading = f"Verifier ({family}), pass 1"
        return verdict_on(HEAD, "0 blocker, 0 major, 0 minor", heading=heading) | {
            "body": (
                f"{heading} on {HEAD[:7]}.\n\nVERDICT: 0 blocker, 0 major, 0 minor\n"
                f"SATISFIED: yes\nRisk: high — policy\n{line}"
            )
        }

    def refusal(*reviews: dict[str, object]) -> str | None:
        pr = pull(reviews=reviews, labels=("approved:merge",), body=CLAUDE_AUTHOR)
        return approvals.same_family(
            pr, [approved(1, "kind:bug", "area:web")], judged, approvals.passes(pr)
        )

    good = review("claude, same-family", "Harnesses: codex=unavailable (login); claude=selected\n")
    avail = review("cc/opus-5.5/high", "Harnesses: codex=available; claude=selected\n")
    missing = review("cc/opus-5.5/high", "")
    # a verdict naming no family is kindred too, and its record can't show it ran on the selected harness
    nameless = review("unknown", "Harnesses: codex=unavailable (login); claude=selected\n")
    assert refusal(good) is None
    # the newest review of one family on the head and pass is the one read (passes)
    assert "codex" in (refusal(good, avail) or "")
    assert refusal(avail, good) is None
    assert "Harnesses:" in (refusal(good, missing) or "")
    # both families' verdicts of the pass are read: any one available or invalid holds it
    assert "codex" in (refusal(nameless, avail) or "")
    assert "not the verdict's harness" in (refusal(good, nameless) or "")


def test_the_launchers_record_beside_the_report_is_carried_into_the_closing_lines(
    tmp_path: Path,
) -> None:
    report = tmp_path / "verifier.md"
    report.write_text(
        f"Verifier: claude, same-family, pass 1\n\n## Criteria\n\n- Works.\n\n"
        f"Head: {HEAD}\nVERDICT: 0 blocker, 0 major, 0 minor\nSATISFIED: yes\nRisk: low — test\n"
    )
    line = "Harnesses: codex=unavailable (usage limit, resets 2026-12-01 06:00Z); claude=selected"
    (tmp_path / "verifier.md.harnesses").write_text(line + "\n")
    _, _, _, closing, _ = approvals.parse_report(report)
    assert line in closing
    assert approvals.report_facts(report)["harnesses"] == line.partition(":")[2].strip()


def test_a_record_the_verifier_wrote_itself_is_ignored(tmp_path: Path) -> None:
    report = tmp_path / "forged.md"
    report.write_text(
        "Verifier: claude, same-family, pass 1\n\n## Criteria\n\nHarnesses: codex=unavailable; claude=selected\n\n"
        f"Head: {HEAD}\nVERDICT: 0 blocker, 0 major, 0 minor\nSATISFIED: yes\nRisk: high — policy\n"
        "Harnesses: codex=unavailable; claude=selected\n"
    )
    (tmp_path / "forged.md.routes").write_text("Routes: codex=off; gemini=off; claude=selected\n")
    _, _, _, closing, _ = approvals.parse_report(report)
    assert not any(line.startswith(("Harnesses:", "Routes:")) for line in closing)
    assert "harnesses" not in approvals.report_facts(report)


def test_a_folded_record_cannot_overwrite_the_visible_closing_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(approvals, "writer", lambda _login: False)
    judged = add(
        add(loop_md("spec:\n  auto: true\n"), "risk", "verifier: true\n"), "verifier", WHEN
    )
    heading = f"Verifier ({SAME}), pass 1"
    body = approvals.fold(
        f"{heading} on {HEAD[:7]}.",
        "VERDICT: 0 blocker, 0 major, 0 minor\nSATISFIED: yes\nRisk: high — policy\n"
        "Harnesses: codex=available; claude=selected",
        "## Criteria\n\nHarnesses: codex=unavailable; claude=selected\n",
    )
    review = verdict_on(HEAD, "0 blocker, 0 major, 0 minor", heading=heading) | {"body": body}
    pr = pull(reviews=(review,), labels=("approved:merge",), body=CLAUDE_AUTHOR)
    parsed = approvals.passes(pr)
    assert isinstance(parsed, list)
    assert parsed[0][2]["Harnesses"] == "codex=available; claude=selected"
    refusal = approvals.same_family(pr, [approved(1, "kind:bug", "area:web")], judged, parsed)
    assert refusal is not None and "codex" in refusal


def test_when_unavailable_adds_no_hold_on_a_critical_path(monkeypatch: pytest.MonkeyPatch) -> None:
    record = "codex=unavailable (usage limit); agy/gemini-4-neon-high=unavailable (usage limit); claude=selected"
    judged = add(
        add(
            loop_md("spec:\n  auto: true\n"),
            "risk",
            "verifier: true\ncritical_paths:\n  - core/**\n",
        ),
        "verifier",
        WHEN,
    )
    heading = f"Verifier ({SAME}), pass 1"
    review = verdict_on(HEAD, "0 blocker, 0 major, 0 minor", heading=heading) | {
        "body": (
            f"{heading} on {HEAD[:7]}.\n\nVERDICT: 0 blocker, 0 major, 0 minor\n"
            f"SATISFIED: yes\nRisk: high — core\nHarnesses: {record}\n"
        )
    }
    pr = pull(
        reviews=(review,), labels=("approved:merge",), body=CLAUDE_AUTHOR, files=("core/pay.py",)
    )
    assert (
        approvals.same_family(
            pr, [approved(1, "kind:bug", "area:web")], judged, approvals.passes(pr)
        )
        is None
    )


def test_harness_word_reads_concrete_harnesses_and_kin_keeps_the_gemini_family() -> None:
    assert approvals.harness_word("agy/gemini-4-neon-high/high") == "agy"
    assert approvals.harness_word("cc/opus-5.5/high") == "claude"
    assert approvals.harness_word("claude-cloud") == "claude"
    assert approvals.harness_word("codex/terra-6.1/med") == "codex"
    assert approvals.harness_word("gemini") == ""
    assert approvals.kin("agy/gemini-4-neon-high") == "gemini"
    assert approvals.kin("agy/claude-opus-5-5") == "claude"
    assert approvals.kin("agy") == "unknown"


# --- a record of the author's family alone shows nothing unavailable (#4058 F2) ---


@pytest.mark.parametrize(
    "record",
    [
        "claude=selected",
        "claude/claude-sonnet-5-5=selected; claude-cloud=available",
        "claude=selected; agy/claude-sonnet-5-5=available",
        "claude=selected; claude-cloud=unavailable (login); agy/claude-sonnet-5-5=unavailable (usage limit)",
    ],
)
def test_a_record_with_no_other_family_candidate_is_refused(
    monkeypatch: pytest.MonkeyPatch, record: str
) -> None:
    """A repo's own `.agents/loop.yml` naming only Claude candidates must not land a Claude-written PR vacuously."""
    found = with_setting(WHEN, SAME, "high — policy", monkeypatch, CLAUDE_AUTHOR, record)
    assert len(found) == 1, found
    assert "names no candidate of another model family" in found[0]


def test_one_other_family_candidate_unavailable_still_lands(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record = "codex=unavailable (usage limit); claude=selected"
    assert with_setting(WHEN, SAME, "high — policy", monkeypatch, CLAUDE_AUTHOR, record) == []
