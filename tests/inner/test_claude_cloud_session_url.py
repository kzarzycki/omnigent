"""A claude-cloud session's create body carries the Omnigent session identity to the VM."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

_BRIDGE_PATH = Path(__file__).parents[2] / "integrations/claude-cloud-acp/claude_cloud_acp.py"
_SESSION_ID = "0" * 32
_SESSION_URL = f"https://omnigent.example.com/c/{_SESSION_ID}"
_SOURCE = {"remote_url": "https://github.com/example-org/example-repo"}


@pytest.fixture
def bridge(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.delenv("OMNIGENT_SESSION_ID", raising=False)
    monkeypatch.delenv("OMNIGENT_SESSION_URL", raising=False)
    spec = importlib.util.spec_from_file_location("claude_cloud_acp_identity", _BRIDGE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(("legacy", "context_key"), [(False, "config"), (True, "session_context")])
@pytest.mark.parametrize(
    "identity",
    [
        {"OMNIGENT_SESSION_ID": _SESSION_ID, "OMNIGENT_SESSION_URL": _SESSION_URL},
        {"OMNIGENT_SESSION_ID": _SESSION_ID},
        {},
    ],
    ids=["session_url_set", "session_url_unset", "no_identity"],
)
def test_cloud_create_body_carries_identity_and_session_url(
    bridge: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    identity: dict[str, str],
    legacy: bool,
    context_key: str,
) -> None:
    for key, value in identity.items():
        monkeypatch.setenv(key, value)

    body = bridge.creation_body("hi", _SOURCE, None, None, legacy=legacy)

    assert body[context_key].get("environment_variables") == (identity or None)
