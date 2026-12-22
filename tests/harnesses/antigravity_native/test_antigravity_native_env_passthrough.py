"""Host env vars reaching a runner-owned ``agy`` terminal."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

from omnigent.host.connect import RUNNER_ENV_PASSTHROUGH_ENV_VAR, _build_runner_env
from omnigent.inner.terminal import terminal_pane_environment
from tests.runner.test_app_sessions_native_terminals_runtime import _run_antigravity_auto_create


@pytest.mark.asyncio
async def test_agy_terminal_env_passthrough(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Listed and ``OTEL_*`` host variables reach agy's pane; other host variables do not."""
    host_env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(tmp_path),
        RUNNER_ENV_PASSTHROUGH_ENV_VAR: "EXAMPLE_SPAN_NAME",
        "EXAMPLE_SPAN_NAME": "example.verdict",
        "OTEL_EXPORTER_OTLP_ENDPOINT": "https://otlp.example.test",
        "OTEL_EXPORTER_OTLP_HEADERS": "authorization=example",
        "EXAMPLE_UNLISTED_SECRET": "not-for-agy",
    }
    runner_env = _build_runner_env(
        host_env,
        server_url="http://ap.example",
        runner_id="runner_example",
        binding_token="example-binding-token",
        workspace=str(tmp_path),
        parent_pid=os.getpid(),
    )
    # The launch runs inside the runner, so the runner's env is the process env.
    monkeypatch.setattr(os, "environ", dict(runner_env))
    specs: list[Any] = []

    await _run_antigravity_auto_create(
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        session_id="conv_env_passthrough",
        snapshot={},
        candidate_ports=[],
        launched_specs=specs,
    )

    [spec] = specs
    assert spec.os_env.sandbox.type == "none"
    pane_env = terminal_pane_environment(
        inherit_env=spec.inherit_env, env=spec.env, env_unset=spec.env_unset
    )
    for name in (
        "EXAMPLE_SPAN_NAME",
        "OTEL_EXPORTER_OTLP_ENDPOINT",
        "OTEL_EXPORTER_OTLP_HEADERS",
    ):
        assert pane_env[name] == host_env[name]
    assert "EXAMPLE_UNLISTED_SECRET" not in pane_env
