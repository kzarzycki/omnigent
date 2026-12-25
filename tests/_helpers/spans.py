"""Read the spans a test's own process records with an in-memory OTel exporter."""

from __future__ import annotations

from collections.abc import Iterable

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter


def install_span_exporter(monkeypatch: pytest.MonkeyPatch) -> InMemorySpanExporter:
    """Turn telemetry on for this test and return the exporter its spans reach."""
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(trace, "_TRACER_PROVIDER", provider)
    monkeypatch.setenv("OMNIGENT_TELEMETRY_ENABLED", "1")
    return exporter


def spans_named(exporter: InMemorySpanExporter, name: str) -> list[ReadableSpan]:
    """Every finished span called *name*, in the order they ended."""
    return [span for span in exporter.get_finished_spans() if span.name == name]


def child_names(exporter: InMemorySpanExporter, parent: ReadableSpan) -> list[str]:
    """The names of *parent*'s direct children, in the order they started."""
    assert parent.context is not None
    children = [
        span
        for span in exporter.get_finished_spans()
        if span.parent is not None and span.parent.span_id == parent.context.span_id
    ]
    return [span.name for span in sorted(children, key=lambda span: span.start_time or 0)]


def assert_no_text(exporter: InMemorySpanExporter, texts: Iterable[str]) -> None:
    """Fail if any of *texts* reached a span's name, attributes, events or status."""
    recorded = "\n".join(
        repr(
            (
                span.name,
                dict(span.attributes or {}),
                [(event.name, dict(event.attributes or {})) for event in span.events],
                span.status.description,
            )
        )
        for span in exporter.get_finished_spans()
    )
    for text in texts:
        assert text not in recorded
