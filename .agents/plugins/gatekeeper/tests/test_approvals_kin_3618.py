"""gatekeeper.py: kin() resolves multi-family harnesses (agy) from their model word (#3618)."""

from __future__ import annotations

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


def _merge_proofs(
    impl: str,
    verifier: str,
    monkeypatch: pytest.MonkeyPatch,
    risk: str = "high — policy",
) -> list[str]:
    monkeypatch.setattr(approvals, "writer", lambda _login: False)
    judged = add(
        add(loop_md("spec:\n  auto: true\n"), "risk", "verifier: true\n"),
        "verifier",
        "same_family: never\n",
    )
    heading = f"Verifier ({verifier}), pass 1"
    review = verdict_on(HEAD, "0 blocker, 0 major, 0 minor", heading=heading) | {
        "body": (
            f"{heading} on {HEAD[:7]}.\n\nVERDICT: 0 blocker, 0 major, 0 minor\n"
            f"SATISFIED: yes\nRisk: {risk}\n"
        )
    }
    body = f"## Evidence\n\nlog line\n\nImpl: {impl} · Session: https://x/c/1\n"
    return approvals.proofs(
        "merge",
        pull(reviews=(review,), labels=("approved:merge",), body=body),
        [approved(1, "kind:bug", "area:web")],
        judged,
    )


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("agy/gemini-4-neon-high/high", "gemini"),
        ("agy/claude-opus-5-5/high", "claude"),
        ("agy/opus-5.5/high", "claude"),
        ("agy/codex-1/med", "codex"),
        ("agy/gpt-5/med", "codex"),
        ("agy/mystery-1/high", "unknown"),
        ("agy/?/high", "unknown"),
        ("agy", "unknown"),
        ("antigravity-native/gemini-4-neon-high/high", "gemini"),
        ("acp:agy-cloud/claude-sonnet-5-5/high", "claude"),
        ("cc/sonnet-5.5/high", "claude"),
        ("claude-cloud/opus-5-5/high", "claude"),
        ("codex/terra-6.1/med", "codex"),
        ("gemini-4", "gemini"),
    ],
)
def test_kin_resolves_multi_family_harnesses_from_model_word(raw: str, expected: str) -> None:
    assert approvals.kin(raw) == expected


def test_four_required_family_pairs_in_check_merge(monkeypatch: pytest.MonkeyPatch) -> None:
    """#3618: agy/gemini vs agy/claude (independent), agy/claude vs cc (same),
    agy/gemini vs agy/gemini (same), codex vs agy/gemini (independent)."""
    # 1. agy/gemini author verified by agy/claude -> independent (allowed)
    assert (
        _merge_proofs(
            "agy/gemini-4-neon-high/high",
            "agy/claude-opus-5-5/high",
            monkeypatch,
        )
        == []
    )
    # 2. cc author verified by agy/claude -> same family (refused)
    found = _merge_proofs(
        "cc/sonnet-5.5/high",
        "agy/claude-opus-5-5/high",
        monkeypatch,
    )
    assert any("verifier.same_family: never" in line for line in found)
    # And the reverse: agy/claude author verified by cc -> same family (refused)
    found_rev = _merge_proofs(
        "agy/claude-opus-5-5/high",
        "cc/sonnet-5.5/high",
        monkeypatch,
    )
    assert any("verifier.same_family: never" in line for line in found_rev)
    # 3. agy/gemini author verified by agy/gemini -> same family (refused)
    found_gem = _merge_proofs(
        "agy/gemini-4-neon-high/high",
        "agy/gemini-4-hydrogen-medium/med",
        monkeypatch,
    )
    assert any("verifier.same_family: never" in line for line in found_gem)
    # 4. codex author verified by agy/gemini -> independent (allowed)
    assert (
        _merge_proofs(
            "codex/terra-6.1/med",
            "agy/gemini-4-hydrogen-medium/med",
            monkeypatch,
        )
        == []
    )


@pytest.mark.parametrize("bad_agy", ["agy/mystery-9/high", "agy/?/high", "agy"])
def test_unknown_or_missing_agy_model_counts_as_kindred(
    monkeypatch: pytest.MonkeyPatch, bad_agy: str
) -> None:
    """A model word that names no known family stays unknown and is refused as kindred (#3618)."""
    # On verifier side
    found = _merge_proofs("cc/sonnet-5.5/high", bad_agy, monkeypatch)
    assert any("verifier.same_family: never" in line for line in found)
    # On author side
    found_author = _merge_proofs(bad_agy, "codex/terra-6.1/med", monkeypatch)
    assert any("verifier.same_family: never" in line for line in found_author)


def test_kin_distinguishes_agy_models_for_a_harness_record() -> None:
    """A `Harnesses:` candidate on agy is of its model's family (#4038): `gemini` stays the Gemini model family."""
    assert approvals.kin("agy/gemini-4-neon-high/high") == "gemini"
    assert approvals.kin("agy/claude-opus-5-5/high") == "claude"
    assert approvals.kin("agy/codex-1/med") == "codex"
    assert approvals.kin("agy/mystery-1/high") == "unknown"
    assert approvals.kin("agy") == "unknown"
