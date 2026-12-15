"""#3725: the validator stays strict on a delta pass's new mutant (a major needs `Caught by: repro|test|acceptance|proof`,
or the mutant on the previous pass's `Mutants:`), and the refusal says which field to write so the verifier rewrites
its own report; verifier.md asks for those fields."""

from __future__ import annotations

from pathlib import Path

import pytest
from approvals_harness import approvals
from test_approvals_delta_mutants import PRIOR, delta, survivor

FIXTURES = Path(__file__).parent / "fixtures" / "verdicts"
VERIFIER_MD = Path(__file__).resolve().parents[2] / "loop/skills/engineering-loop/verifier.md"
NO_MUTANTS = "Verifier: codex, pass 1\n\n## Correctness\n\n### F1 (major) a.py:1: x\n\nit fails\n"


def report_status(tmp_path: Path, text: str, prior: str = NO_MUTANTS) -> int:
    report, before = tmp_path / "report.md", tmp_path / "prior.md"
    report.write_text(text)
    before.write_text(prior)
    return approvals.main(["report", str(report), "--prior", str(before)])


def test_the_pass_2_report_that_was_refused_is_still_refused_and_the_refusal_says_what_to_write(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # the verifier's own pass-2 report for #3717, unedited: a major, a new mutant, a `Repro:` line, no `Caught by:`
    text = (FIXTURES / "pass2-new-mutant-with-repro.md").read_text()
    assert report_status(tmp_path, text) == 1
    out = capsys.readouterr().out
    assert (
        "Caught by: repro|test|acceptance|proof" in out
        and "Mutants:" in out
        and "path or name alone" in out
    )


def test_the_same_report_rewritten_with_the_field_the_refusal_names_posts(tmp_path: Path) -> None:
    text = (FIXTURES / "pass2-new-mutant-with-repro.md").read_text()
    rewritten = text.replace("Origin: regression", "Caught by: repro\nOrigin: regression", 1)
    assert rewritten != text and report_status(tmp_path, rewritten) == 0


def test_a_minor_with_a_new_mutant_posts_unedited(tmp_path: Path) -> None:
    # the verifier's own pass-2 report for #3720 (F3, a minor), unedited: never refused
    assert report_status(tmp_path, (FIXTURES / "pass2-minor-new-mutant.md").read_text()) == 0


@pytest.mark.parametrize("repro", ["", "Repro: uv run pytest -q tests/test_x.py\n"])
def test_a_major_with_a_new_mutant_stays_refused_whatever_its_repro_line_says(
    tmp_path: Path, repro: str
) -> None:
    text = delta(survivor("rename the helper") + repro, "0 blocker, 1 major, 0 minor")
    assert report_status(tmp_path, text, PRIOR) == 1


def test_a_listed_mutant_and_a_caught_by_line_both_still_post(tmp_path: Path) -> None:
    assert (
        report_status(
            tmp_path, delta(survivor("drop the guard"), "0 blocker, 1 major, 0 minor"), PRIOR
        )
        == 0
    )
    caught = survivor("rename the helper") + "Caught by: repro\n"
    assert report_status(tmp_path, delta(caught, "0 blocker, 1 major, 0 minor"), PRIOR) == 0


def test_verifier_md_asks_for_the_fields_the_validator_reads() -> None:
    text = " ".join(VERIFIER_MD.read_text().split())
    for needed in (
        "`Caught by: repro|test|acceptance|proof`",
        "`Mutant:` line holding the patch path or name alone",
        "`approvals.py report <report> --prior <the previous report>`",
    ):
        assert needed in text
