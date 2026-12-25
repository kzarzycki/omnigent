"""Spans around a runner's claude-native terminal bootstrap and readiness wait."""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast

import httpx
import pytest

from omnigent.harnesses.claude_native import bridge as claude_native_bridge
from omnigent.inner.terminal import TerminalInstance
from omnigent.runner.app import _auto_create_claude_terminal
from omnigent.runner.native.orchestration import _observe_terminal_interactive
from tests._helpers.spans import assert_no_text, install_span_exporter, spans_named
from tests.runner.test_app_sessions_native_terminals_autocreate import (
    _no_op_forwarder,
    _RecordingClaudeRegistry,
)


async def test_claude_bootstrap_records_home_setup_and_cli_start(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(claude_native_bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(claude_native_bridge, "_BRIDGE_ROOT", tmp_path / "root")
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8000")
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.forwarder.supervise_forwarder",
        _no_op_forwarder,
    )
    exporter = install_span_exporter(monkeypatch)
    captured: dict[str, Any] = {}

    async with httpx.AsyncClient(
        base_url="http://test-server",
        transport=httpx.MockTransport(lambda _request: httpx.Response(200, json={"labels": {}})),
    ) as server:
        await _auto_create_claude_terminal(
            "conv_spans",
            _RecordingClaudeRegistry(captured),
            lambda _sid, _event: None,
            server_client=server,
        )

    assert "spec" in captured
    for name in ("harness.home_setup", "harness.cli_start"):
        (span,) = spans_named(exporter, name)
        assert dict(span.attributes or {}) == {
            "omnigent.harness": "claude-native",
            "session.id": "conv_spans",
            "omnigent.outcome": "ok",
        }
    assert_no_text(exporter, [str(tmp_path)])


@pytest.mark.parametrize(
    ("screen", "outcome"),
    [("pane-composer", "ok"), ("pane-booting", "timeout")],
    ids=["ready", "stuck"],
)
async def test_the_readiness_observer_records_harness_ready(
    monkeypatch: pytest.MonkeyPatch, screen: str, outcome: str
) -> None:
    class _Pane:
        running = True
        diagnostic_id = "pane-1"

        async def read(self) -> dict[str, str]:
            return {"screen": screen}

    exporter = install_span_exporter(monkeypatch)

    await _observe_terminal_interactive(
        session_id="conv_ready",
        terminal_id="terminal_claude_main",
        harness="claude-native",
        readiness_signal="claude_composer",
        instance=cast(TerminalInstance, _Pane()),
        is_interactive=lambda text: text == "pane-composer",
        timeout_s=0.0,
    )

    (ready,) = spans_named(exporter, "harness.ready")
    assert (ready.attributes or {})["omnigent.outcome"] == outcome
    assert_no_text(exporter, [screen])
