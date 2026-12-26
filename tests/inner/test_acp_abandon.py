"""Whether a turn Omnigent gives up on is cancelled at the ACP agent."""

from __future__ import annotations

import asyncio
import contextlib
import json
import sys
from pathlib import Path

import pytest

from omnigent.inner.acp_executor import AcpAgentConfig, AcpExecutor
from omnigent.inner.acp_harness import _build_acp_executor
from omnigent.inner.acp_shared_process import SharedAgentProcesses
from omnigent.onboarding.acp_auth import acp_agents, acp_agents_settings
from omnigent.runtime.workflow import _build_acp_spawn_env
from omnigent.spec.types import AgentSpec, ExecutorSpec
from tests._helpers.polling import poll_until_async

# Answers one prompt; what it declares about itself comes as its argument.
_AGENT = """
import json, sys
def out(**m): print(json.dumps({"jsonrpc": "2.0", **m}), flush=True)
for line in sys.stdin:
    m = json.loads(line)
    method, mid = m.get("method"), m.get("id")
    if method == "initialize":
        out(id=mid, result={"protocolVersion": 1, "agentCapabilities": json.loads(sys.argv[1])})
    elif method == "session/new":
        out(id=mid, result={"sessionId": "s1"})
    elif method == "session/prompt":
        out(id=mid, result={"stopReason": "end_turn"})
"""


@pytest.mark.parametrize("embedded", [False, True])
@pytest.mark.parametrize(
    ("configured", "outlives", "cancelled"),
    [
        (None, True, False),  # its work goes on, and it shows the rest later
        (None, False, True),
        (True, True, True),  # what the entry says wins either way
        (True, False, True),
        (False, True, False),
        (False, False, False),
    ],
)
async def test_an_abandoned_turn_is_cancelled_unless_the_agents_work_outlives_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    configured: bool | None,
    outlives: bool,
    cancelled: bool,
    embedded: bool,
) -> None:
    script = tmp_path / "agent.py"
    script.write_text(_AGENT)
    declares = json.dumps({"omnigentPromptPickup": True} if outlives else {}).replace(" ", "")
    entry: dict[str, object] = {
        "name": "Cloud",
        "command": f"{sys.executable} {script} '{declares}'",
        "omnigent_mcp": False,
    }
    if configured is not None:
        entry["cancel_on_abandon"] = configured
    config: dict[str, object] = {"harness": "acp:cloud"}
    if embedded:
        config["acp_agent"] = entry
    else:
        (tmp_path / "config.yaml").write_text(json.dumps({"acp": {"agents": [entry]}}))
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
    spec = AgentSpec(
        spec_version=1, name="a", executor=ExecutorSpec(type="omnigent", config=config)
    )
    settings = {**_build_acp_spawn_env(spec), "HARNESS_ACP_CWD": str(tmp_path)}
    executor = _build_acp_executor(settings=settings)
    try:
        async for _ in executor.run_turn([{"role": "user", "content": "hi"}], [], ""):
            pass
        assert executor.interrupt_on_abandon() is cancelled
    finally:
        await executor.close()


@pytest.mark.parametrize("configured", [None, True, False])
def test_the_entry_is_saved_as_it_was_written(configured: bool | None) -> None:
    entry: dict[str, object] = {"name": "Cloud", "command": "cloud-bridge"}
    if configured is not None:
        entry["cancel_on_abandon"] = configured
    settings = {"acp": {"agents": [entry]}}
    assert acp_agents_settings(acp_agents(settings)) == settings


_SHARED_AGENT = """
import json, sys
from pathlib import Path

caps = json.loads(sys.argv[1])
cancelled = Path(sys.argv[2])
prompted = Path(sys.argv[3])
next_session = 0

def out(**m):
    print(json.dumps({"jsonrpc": "2.0", **m}), flush=True)

for line in sys.stdin:
    m = json.loads(line)
    method, mid = m.get("method"), m.get("id")
    if method == "initialize":
        out(id=mid, result={"protocolVersion": 1, "agentCapabilities": caps})
    elif method == "session/new":
        next_session += 1
        out(id=mid, result={"sessionId": f"s{next_session}"})
    elif method == "session/prompt":
        if m["params"]["sessionId"] == "s1":
            prompted.write_text("started")
        else:
            out(id=mid, result={"stopReason": "end_turn"})
    elif method == "session/cancel":
        with cancelled.open("a") as fh:
            fh.write(m["params"]["sessionId"] + "\\n")
        out(id=mid, result={}) if mid is not None else None
"""


@pytest.mark.parametrize(
    ("configured", "outlives", "cancelled"),
    [
        (None, True, False),
        (None, False, True),
        (True, True, True),
        (False, False, False),
    ],
)
async def test_a_shared_process_cancels_on_release_only_when_interrupt_on_abandon_is_true(
    tmp_path: Path,
    configured: bool | None,
    outlives: bool,
    cancelled: bool,
) -> None:
    script = tmp_path / "shared_agent.py"
    script.write_text(_SHARED_AGENT)
    cancelled_log = tmp_path / "cancelled.log"
    prompted_marker = tmp_path / "prompted"
    declares = json.dumps({"omnigentPromptPickup": True} if outlives else {}).replace(" ", "")
    config = AcpAgentConfig(
        command=f"{sys.executable} {script} '{declares}' {cancelled_log} {prompted_marker}",
        omnigent_mcp=False,
        cancel_on_abandon=True if configured is None else configured,
        cancel_on_abandon_set=configured is not None,
    )
    processes = SharedAgentProcesses()
    first = AcpExecutor(config, cwd=str(tmp_path), open_shared_process=processes.open)
    second = AcpExecutor(config, cwd=str(tmp_path), open_shared_process=processes.open)

    async def run_first() -> None:
        async for _ in first.run_turn([{"role": "user", "content": "hi"}], [], ""):
            pass

    try:
        # Start the first turn so session s1 has an in-flight session/prompt.
        turn_task = asyncio.create_task(run_first())
        await poll_until_async(prompted_marker.exists, timeout_s=5)

        # Keep a second handle open so closing the first releases s1 without killing the process.
        async for _ in second.run_turn([{"role": "user", "content": "other"}], [], ""):
            pass

        await first.close()
        turn_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await turn_task
        # A follow-up turn on the same stdin forces the agent to process any prior session/cancel.
        async for _ in second.run_turn([{"role": "user", "content": "flush"}], [], ""):
            pass

        seen = cancelled_log.read_text().splitlines() if cancelled_log.exists() else []
        assert seen == (["s1"] if cancelled else [])
        assert first.interrupt_on_abandon() is cancelled
    finally:
        await first.close()
        await second.close()
