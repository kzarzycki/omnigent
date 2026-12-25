"""Whether a turn Omnigent gives up on is cancelled at the ACP agent."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from omnigent.inner.acp_harness import _build_acp_executor
from omnigent.onboarding.acp_auth import acp_agents, acp_agents_settings
from omnigent.runtime.workflow import _build_acp_spawn_env
from omnigent.spec.types import AgentSpec, ExecutorSpec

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
