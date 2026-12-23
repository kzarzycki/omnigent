"""Spans around a host's runner launches."""

from __future__ import annotations

import asyncio
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from omnigent.host.connect import HostProcess
from omnigent.host.frames import HostLaunchRunnerFrame, HostLaunchRunnerResultFrame
from omnigent.host.identity import HostIdentity


@pytest.fixture
def exporter(monkeypatch: pytest.MonkeyPatch) -> Iterator[InMemorySpanExporter]:
    memory = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(memory))
    monkeypatch.setattr(trace, "_TRACER_PROVIDER", provider)
    monkeypatch.setenv("OMNIGENT_TELEMETRY_ENABLED", "1")
    yield memory


def _host() -> HostProcess:
    host = HostProcess(
        identity=HostIdentity(host_id="host_spans", name="span-host"),
        server_url="http://localhost:8000",
    )
    host._auth_token_factory = lambda: "token"
    host._auth_token_factory_resolved = True
    return host


def _frame(workspace: Path, **fields: Any) -> HostLaunchRunnerFrame:
    return HostLaunchRunnerFrame(
        request_id="req_1", binding_token="binding", workspace=str(workspace), **fields
    )


async def _launch(
    frame: HostLaunchRunnerFrame,
    command: list[str] | OSError,
    host: HostProcess | None = None,
) -> HostLaunchRunnerResultFrame:
    """Launch with the runner process replaced by *command*, then clean up."""
    host = host or _host()
    popen = subprocess.Popen

    def fake_popen(args: list[str], **kwargs: Any) -> subprocess.Popen[bytes]:
        if isinstance(command, OSError):
            raise command
        proc = popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if command[0] != "sleep":
            proc.wait()
        return proc

    try:
        with patch("omnigent.host.connect.subprocess.Popen", side_effect=fake_popen):
            return await host._handle_launch(frame)
    finally:
        host._cleanup_runners()
        for task in host._watcher_tasks:
            task.cancel()


def _only_span(exporter: InMemorySpanExporter, name: str) -> ReadableSpan:
    (span,) = [s for s in exporter.get_finished_spans() if s.name.startswith("omnigent.runner.")]
    assert span.name == name
    return span


@pytest.mark.parametrize(
    ("command", "outcome"),
    [
        (["sleep", "10"], "launched"),
        (["false"], "early_exit"),
        (OSError("no interpreter"), "spawn_failed"),
    ],
)
async def test_spawn_span_carries_bounded_attributes(
    exporter: InMemorySpanExporter,
    tmp_path: Path,
    command: list[str] | OSError,
    outcome: str,
) -> None:
    frame = _frame(tmp_path, session_id="conv_abc", superseded_runner_ids=())

    await _launch(frame, command)

    span = _only_span(exporter, "omnigent.runner.spawn")
    assert dict(span.attributes or {}) == {
        "omnigent.session.id": "conv_abc",
        "omnigent.host": "span-host",
        "omnigent.runner.outcome": outcome,
    }


async def test_preflight_refusal_names_the_harness(
    exporter: InMemorySpanExporter, tmp_path: Path
) -> None:
    frame = _frame(tmp_path, harness="claude-sdk")

    with patch("omnigent.host.connect.harness_is_configured", return_value=False):
        result = await _launch(frame, ["sleep", "10"])

    assert result.status == "failed"
    span = _only_span(exporter, "omnigent.runner.spawn")
    assert dict(span.attributes or {}) == {
        "omnigent.agent": "claude-sdk",
        "omnigent.host": "span-host",
        "omnigent.runner.outcome": "refused",
    }


@pytest.mark.parametrize(
    "fields",
    [{"recovery": True}, {"superseded_runner_ids": ("runner_old",)}],
)
async def test_launch_replacing_a_runner_is_a_revive(
    exporter: InMemorySpanExporter, tmp_path: Path, fields: dict[str, Any]
) -> None:
    await _launch(_frame(tmp_path, session_id="conv_abc", **fields), ["sleep", "10"])

    _only_span(exporter, "omnigent.runner.revive")


async def test_launch_for_a_session_with_a_tracked_runner_is_a_revive(
    exporter: InMemorySpanExporter, tmp_path: Path
) -> None:
    host = _host()
    popen = subprocess.Popen

    def fake_popen(args: list[str], **kwargs: Any) -> subprocess.Popen[bytes]:
        return popen(["sleep", "10"])

    with patch("omnigent.host.connect.subprocess.Popen", side_effect=fake_popen):
        await host._handle_launch(_frame(tmp_path, session_id="conv_abc"))
    exporter.clear()

    await _launch(_frame(tmp_path, session_id="conv_abc"), ["sleep", "10"], host)

    _only_span(exporter, "omnigent.runner.revive")


@pytest.mark.parametrize(
    ("error", "outcome"),
    [(asyncio.CancelledError(), "cancelled"), (RuntimeError("boom"), "spawn_failed")],
)
async def test_span_ends_when_the_launch_raises(
    exporter: InMemorySpanExporter, tmp_path: Path, error: BaseException, outcome: str
) -> None:
    with (
        patch("omnigent.host.connect.harness_is_configured", side_effect=error),
        pytest.raises(type(error)),
    ):
        await _launch(_frame(tmp_path, harness="claude-sdk"), ["sleep", "10"])

    span = _only_span(exporter, "omnigent.runner.spawn")
    assert (span.attributes or {})["omnigent.runner.outcome"] == outcome


async def test_disabled_telemetry_emits_no_span(
    exporter: InMemorySpanExporter, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OMNIGENT_TELEMETRY_ENABLED")

    result = await _launch(_frame(tmp_path, session_id="conv_abc"), ["sleep", "10"])

    assert result.status == "launched"
    assert exporter.get_finished_spans() == ()
