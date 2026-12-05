"""Compaction-window derivation and the Gemini window fallback."""

from __future__ import annotations

import pytest

from omnigent.context_fill import (
    DEFAULT_COMPACTION_WINDOW_RATIO,
    GEMINI_FALLBACK_CONTEXT_WINDOW,
    compute_compaction_window,
    fallback_context_window,
    parse_compaction_window_ratio,
)


@pytest.mark.parametrize("window", [None, 0, -5])
def test_unknown_window_has_no_compaction_window(window: int | None) -> None:
    assert compute_compaction_window(window) is None


@pytest.mark.parametrize(
    ("window", "expected"),
    [(1_000_000, 800_000), (200_000, 160_000), (128_000, 102_400)],
)
def test_default_ratio_applies_to_claude_codex_and_gemini_windows(
    window: int, expected: int
) -> None:
    assert DEFAULT_COMPACTION_WINDOW_RATIO == 0.8
    assert compute_compaction_window(window) == expected


def test_ratio_override() -> None:
    assert compute_compaction_window(1_000_000, ratio=0.5) == 500_000


def test_absolute_cap_beats_ratio_and_is_clamped_to_the_model_window() -> None:
    assert compute_compaction_window(1_000_000, autocompact_tokens=150_000, ratio=0.5) == 150_000
    assert compute_compaction_window(100_000, autocompact_tokens=900_000) == 100_000


def test_never_returns_zero() -> None:
    assert compute_compaction_window(1, ratio=0.01) == 1


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("0.9", 0.9), (0.5, 0.5), (1, 1.0), (" 0.75 ", 0.75), (None, None), ("", None)],
)
def test_parse_ratio_accepts_valid(raw: object, expected: float | None) -> None:
    assert parse_compaction_window_ratio(raw, source="t") == expected


@pytest.mark.parametrize("raw", ["abc", "0", "-0.1", "1.5", "nan", "inf", True, [0.5]])
def test_parse_ratio_rejects_invalid(raw: object, caplog: pytest.LogCaptureFixture) -> None:
    assert parse_compaction_window_ratio(raw, source="t") is None


def test_gemini_display_name_falls_back_to_family_window(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("omnigent.llms.context_window.find_model_context_window", lambda _m: None)
    assert fallback_context_window("Gemini 3.1 Pro (High)") == GEMINI_FALLBACK_CONTEXT_WINDOW


def test_catalog_window_wins_over_family_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "omnigent.llms.context_window.find_model_context_window", lambda _m: 2_000_000
    )
    assert fallback_context_window("gemini-x") == 2_000_000


def test_unknown_non_gemini_model_has_no_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("omnigent.llms.context_window.find_model_context_window", lambda _m: None)
    assert fallback_context_window("mystery-model") is None
    assert fallback_context_window(None) is None
