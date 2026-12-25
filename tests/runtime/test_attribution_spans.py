"""The attribution-span helpers: tree gating, outcomes and error redaction."""

from __future__ import annotations

import asyncio

import pytest

from omnigent.runtime import attribution_spans
from tests._helpers.spans import (
    assert_no_text,
    child_names,
    install_span_exporter,
    spans_named,
)

_PROMPT = "please rotate the key: marker-only prompt"


def test_child_spans_record_only_inside_a_tree(monkeypatch: pytest.MonkeyPatch) -> None:
    exporter = install_span_exporter(monkeypatch)

    @attribution_spans.traced("verify")
    def verify() -> None:
        attribution_spans.annotate(retries=2)

    verify()
    with attribution_spans.child_span("paste"):
        pass
    attribution_spans.start_child("lock_wait").end()
    assert exporter.get_finished_spans() == ()

    with attribution_spans.span("runner.inject", harness="claude-native", session_id="conv_1"):
        verify()

    (root,) = spans_named(exporter, "runner.inject")
    assert child_names(exporter, root) == ["verify"]
    assert dict(root.attributes or {}) == {
        "omnigent.harness": "claude-native",
        "session.id": "conv_1",
        "omnigent.outcome": "ok",
    }
    (child,) = spans_named(exporter, "verify")
    assert dict(child.attributes or {}) == {"omnigent.retries": 2, "omnigent.outcome": "ok"}


@pytest.mark.parametrize(
    ("error", "outcome"),
    [(RuntimeError(_PROMPT), "error"), (asyncio.CancelledError(_PROMPT), "cancelled")],
    ids=["error", "cancelled"],
)
async def test_a_failure_is_recorded_by_type_only(
    monkeypatch: pytest.MonkeyPatch, error: BaseException, outcome: str
) -> None:
    exporter = install_span_exporter(monkeypatch)

    @attribution_spans.phased("claude-native", "harness.home_setup")
    async def boot(session_id: str) -> None:
        attribution_spans.enter_phase("harness.cli_start")
        with attribution_spans.span("api.message_post"):
            raise error

    with pytest.raises(type(error)):
        await boot("conv_1")

    for name in ("api.message_post", "harness.cli_start"):
        (span,) = spans_named(exporter, name)
        assert (span.attributes or {})["omnigent.outcome"] == outcome
        assert (span.attributes or {})["error.type"] == type(error).__name__
    assert_no_text(exporter, [_PROMPT])


def test_nothing_is_recorded_with_telemetry_off(monkeypatch: pytest.MonkeyPatch) -> None:
    exporter = install_span_exporter(monkeypatch)
    monkeypatch.delenv("OMNIGENT_TELEMETRY_ENABLED")

    with attribution_spans.span("runner.inject"), attribution_spans.child_span("paste"):
        attribution_spans.annotate_root(outcome="denied")

    assert exporter.get_finished_spans() == ()
