"""The spec a session's runner runs: the sub-agent's for a sub-agent session."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from omnigent.server.routes._sessions import helpers
from omnigent.spec.types import AgentSpec, ExecutorSpec


def _bundle() -> AgentSpec:
    coder = AgentSpec(
        spec_version=1, name="coder", executor=ExecutorSpec(config={"harness": "claude-native"})
    )
    return AgentSpec(spec_version=1, name="lead", sub_agents=[coder])


@pytest.mark.parametrize(
    ("sub_agent_name", "expected"),
    [(None, "lead"), ("coder", "coder"), ("unknown", "lead")],
)
def test_effective_spec_follows_sub_agent_name(
    monkeypatch: pytest.MonkeyPatch, sub_agent_name: str | None, expected: str
) -> None:
    """A sub-agent session resolves its own spec; a missing sub-agent falls back to the root."""
    monkeypatch.setattr(helpers, "_load_agent_spec_for_session", lambda *a, **k: _bundle())
    conv = SimpleNamespace(sub_agent_name=sub_agent_name)

    spec = helpers._load_session_effective_spec(conv, None)  # type: ignore[arg-type]

    assert spec is not None
    assert spec.name == expected


def test_effective_spec_is_none_without_an_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    """No loadable agent stays ``None``, even for a sub-agent session."""
    monkeypatch.setattr(helpers, "_load_agent_spec_for_session", lambda *a, **k: None)

    conv = SimpleNamespace(sub_agent_name="coder")

    assert helpers._load_session_effective_spec(conv, None) is None  # type: ignore[arg-type]
