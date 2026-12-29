"""Which sessions count as cloud bridges, taking no ``max_running_sessions`` slot."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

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
