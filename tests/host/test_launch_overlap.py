"""A runner launch overlaps its independent preparation steps."""

from __future__ import annotations

import threading
from pathlib import Path
from unittest.mock import Mock

import pytest

from omnigent.host.connect import HostProcess
from omnigent.host.frames import HostLaunchRunnerFrame
from omnigent.host.identity import HostIdentity
from tests.budgets import budget


@pytest.mark.asyncio
async def test_handle_launch_reads_the_auth_token_during_the_harness_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The harness check only passes once the token read has begun, so a launch
    that did one after the other would be refused."""
    host = HostProcess(
        identity=HostIdentity(host_id="host_test_overlap", name="test-laptop"),
        server_url="http://localhost:8000",
    )
    token_read = threading.Event()

    def _token(*, initialize: bool = True) -> str:
        assert initialize is False
        token_read.set()
        return "host-bearer"

    monkeypatch.setattr(host, "_current_auth_token", _token)
    monkeypatch.setattr(
        "omnigent.host.connect.harness_is_configured",
        lambda _harness: token_read.wait(timeout=budget(5.0)),
    )
    spawn = Mock(side_effect=OSError("stop here"))
    monkeypatch.setattr(host, "_spawn_runner_proc", spawn)

    result = await host._handle_launch(
        HostLaunchRunnerFrame(
            request_id="req_overlap",
            binding_token="token_overlap",
            workspace=str(tmp_path),
            harness="claude-native",
        )
    )

    assert result.error == "failed to spawn runner: stop here"
    assert "host-bearer" in spawn.call_args.args[0].values()
