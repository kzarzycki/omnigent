"""approvals.py: a satisfied verdict from a fallback verifier (Gemini through agy) lands a high-risk change; a same-family one lands only under loop.md's verifier.same_family (#609)."""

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

OWNED = ("approved:merge",)


def gate(family: str, risk: str, monkeypatch: pytest.MonkeyPatch, policy: str = "") -> list[str]:
    monkeypatch.setattr(approvals, "writer", lambda _login: False)
    judged = add(loop_md("spec:\n  auto: true\n"), "risk", f"verifier: true\n{policy}")
    heading = f"Verifier ({family}), pass 1"
    review = verdict_on(HEAD, "0 blocker, 0 major, 0 minor", heading=heading) | {
        "body": f"{heading} on {HEAD[:7]}.\n\nVERDICT: 0 blocker, 0 major, 0 minor\nSATISFIED: yes\nRisk: {risk}\n"
    }
    return approvals.proofs(
        "merge",
        pull(reviews=[review], labels=OWNED),
        [approved(1, "kind:bug", "area:web")],
        judged,
    )


@pytest.mark.parametrize(
    "family",
    # bare `agy` carries no model word and is unknown under #3618; a Gemini model through agy names its family
    ["agy/gemini-4-hydrogen-medium/?", "agy/gemini-4", "gemini-4"],
)
@pytest.mark.parametrize("risk", ["low — a fixture", "high — CI permissions"])
def test_a_satisfied_fallback_verdict_lands_at_any_risk(
    monkeypatch: pytest.MonkeyPatch, family: str, risk: str
) -> None:
    assert gate(family, risk, monkeypatch) == []


def test_the_dated_override_is_gone(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The key is unknown now: it warns (#2475) and has no effect."""
    gate("codex/terra-6.1/med", "low", monkeypatch, "lower_tier_until: 2099-01-01\n")
    assert "lower_tier_until" in capsys.readouterr().err
