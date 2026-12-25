"""``shared_worker`` on an ACP agent entry, from the config file to the spawn environment."""

from __future__ import annotations

import json

import pytest

from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec, SandboxResourcesSpec
from omnigent.onboarding.acp_auth import acp_agents, acp_agents_settings
from omnigent.runtime import workflow
from omnigent.spec.types import AgentSpec, ExecutorSpec

_AGENT = {"name": "Cloud", "command": "cloud-bridge"}
_SOURCE = {
    "acp_session_cloud_remote_url": "https://github.com/example/one",
    "acp_session_cloud_ref": "main",
    "acp_session_cloud_environment_id": "env_01OneOneOne",
}


def _spawn_env(agent: dict[str, object], os_env: OSEnvSpec | None = None) -> dict[str, str]:
    config = {"harness": "acp:cloud", "acp_agent": agent, **_SOURCE}
    executor = ExecutorSpec(type="omnigent", config=config)
    return workflow._build_acp_spawn_env(
        AgentSpec(spec_version=1, name="agent", executor=executor, os_env=os_env)
    )


def test_shared_worker_round_trips_only_when_enabled() -> None:
    agents = [{**_AGENT, "shared_worker": True}, {"name": "Goose", "command": "goose acp"}]
    entries = acp_agents({"acp": {"agents": agents}})

    assert [entry.shared_worker for entry in entries] == [True, False]
    assert acp_agents_settings(entries) == {"acp": {"agents": agents}}
    with pytest.raises(ValueError, match="shared_worker must be a boolean"):
        acp_agents({"acp": {"agents": [{**_AGENT, "shared_worker": "true"}]}})
    with pytest.raises(ValueError, match="shared_worker must be a boolean"):
        _spawn_env({**_AGENT, "shared_worker": "true"})


def test_a_shared_sessions_cloud_source_travels_only_in_its_session_request() -> None:
    alone, shared = _spawn_env(_AGENT), _spawn_env({**_AGENT, "shared_worker": True})

    assert "HARNESS_ACP_SHARED_WORKER" not in alone
    assert alone["CLAUDE_CLOUD_REF"] == "main"
    assert "CLAUDE_CLOUD_REF" in alone["HARNESS_ACP_ENV_PASSTHROUGH"]
    assert shared["HARNESS_ACP_SHARED_WORKER"] == "1"
    assert not [name for name in shared if name.startswith("CLAUDE_CLOUD_")]
    assert "HARNESS_ACP_ENV_PASSTHROUGH" not in shared
    meta = json.loads(shared["HARNESS_ACP_SESSION_NEW_META"])["claudeCloud"]
    assert meta == {
        "remote_url": "https://github.com/example/one",
        "ref": "main",
        "environment_id": "env_01OneOneOne",
    }


@pytest.mark.parametrize(
    ("os_env", "windows", "shares"),
    [
        (None, False, True),
        (None, True, False),
        (OSEnvSpec(sandbox=OSEnvSandboxSpec(type="none")), False, True),
        (OSEnvSpec(), False, False),  # no sandbox named: the platform's default one
        (OSEnvSpec(sandbox=OSEnvSandboxSpec(type="linux_bwrap")), False, False),
        (
            OSEnvSpec(
                sandbox=OSEnvSandboxSpec(
                    type="none", resources=SandboxResourcesSpec(memory_max="4G")
                )
            ),
            False,
            False,
        ),
    ],
)
def test_a_confined_or_limited_session_never_shares(
    monkeypatch: pytest.MonkeyPatch, os_env: OSEnvSpec | None, windows: bool, shares: bool
) -> None:
    monkeypatch.setattr(workflow, "IS_WINDOWS", windows)

    env = _spawn_env({**_AGENT, "shared_worker": True}, os_env)

    assert ("HARNESS_ACP_SHARED_WORKER" in env) is shares
    assert ("CLAUDE_CLOUD_REF" in env) is not shares
