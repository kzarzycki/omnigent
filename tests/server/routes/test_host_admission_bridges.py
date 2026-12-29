"""Which sessions count as cloud bridges, taking no ``max_running_sessions`` slot."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from omnigent import runtime
from omnigent.host_capabilities import HostPlacement
from omnigent.runtime import _globals
from omnigent.server.routes import _host_admission

_SPECS = {
    "bridge": SimpleNamespace(
        executor=SimpleNamespace(type="omnigent", config={"harness": "acp:claude-cloud"})
    ),
    "local": SimpleNamespace(
        executor=SimpleNamespace(type="omnigent", config={"harness": "codex"})
    ),
}


@pytest.mark.parametrize(
    ("spec", "override", "expected"),
    [
        ("bridge", None, True),
        ("bridge", "acp", True),
        ("bridge", "codex", False),
        ("local", None, False),
        ("local", "acp:claude-cloud", True),
        ("local", "acp:devin", False),
    ],
)
def test_the_harness_override_decides_over_the_spec(
    spec: str, override: str | None, expected: bool
) -> None:
    assert _host_admission.is_cloud_bridge(_SPECS[spec], override) is expected


def test_an_unreadable_agent_takes_a_slot(monkeypatch: pytest.MonkeyPatch) -> None:
    def _broken(agent_id: str) -> object:
        raise OSError("bundle gone")

    monkeypatch.setattr(_globals, "_agent_store", SimpleNamespace(get=_broken))

    assert _host_admission.agent_is_cloud_bridge("ag_1") is False


def test_a_missing_agent_takes_a_slot(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_globals, "_agent_store", SimpleNamespace(get=lambda agent_id: None))

    assert _host_admission.agent_is_cloud_bridge("ag_gone", "acp:claude-cloud") is False


def test_no_spec_takes_a_slot() -> None:
    assert _host_admission.is_cloud_bridge(None, "acp:claude-cloud") is False


@pytest.mark.parametrize(
    ("harness_override", "sub_agent_name", "counted"),
    [
        (None, None, 0),
        ("codex", None, 1),
        (None, "helper", 1),
    ],
)
def test_the_count_reads_each_sessions_override_and_sub_agent(
    monkeypatch: pytest.MonkeyPatch,
    harness_override: str | None,
    sub_agent_name: str | None,
    counted: int,
) -> None:
    helper = SimpleNamespace(name="helper", sub_agents=[], executor=_SPECS["local"].executor)
    root = SimpleNamespace(name="lead", sub_agents=[helper], executor=_SPECS["bridge"].executor)
    agent = SimpleNamespace(id="ag_1", bundle_location="ag_1/x", operator_authored=True)
    conv = SimpleNamespace(
        agent_id="ag_1", harness_override=harness_override, sub_agent_name=sub_agent_name
    )
    monkeypatch.setattr(_globals, "_agent_store", SimpleNamespace(get=lambda agent_id: agent))
    monkeypatch.setattr(
        runtime, "get_agent_cache", lambda: SimpleNamespace(load_spec=lambda *a, **kw: root)
    )
    store = SimpleNamespace(
        list_unarchived_host_running_sessions=lambda hosts, **kw: [
            ("s_1", "s_1", "host_1", "running")
        ],
        get_conversation=lambda session_id: conv,
    )

    assert _host_admission.count_running_sessions(store, "host_1") == counted


def test_a_launch_on_a_host_with_no_session_cap_reads_no_agent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads: list[str] = []
    monkeypatch.setattr(_globals, "_agent_store", SimpleNamespace(get=reads.append))
    conv = SimpleNamespace(agent_id="ag_1", harness_override=None, sub_agent_name=None)

    _host_admission.require_host_capacity(
        host=SimpleNamespace(host_id="host_1", name="workstation"),
        conn=SimpleNamespace(resources=None),
        host_registry=SimpleNamespace(host_placement=lambda host_id: HostPlacement(max_load=4.0)),
        conversation_store=None,
        session_id="s_new",
        conversation=conv,
    )

    assert reads == []
