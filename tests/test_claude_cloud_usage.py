"""The claude-cloud bridge prices Opus and Sonnet turns at their family's rates."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

_BRIDGE_PATH = Path(__file__).parents[1] / "integrations/claude-cloud-acp/claude_cloud_acp.py"
_USAGE = {
    "input_tokens": 1_000_000,
    "output_tokens": 1_000_000,
    "cache_read_input_tokens": 1_000_000,
    "cache_creation_input_tokens": 1_000_000,
}


@pytest.fixture
def bridge() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "claude_cloud_acp_rates_under_test", _BRIDGE_PATH
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    ("model", "cost"),
    [
        ("claude-opus-5-6", 4 + 20 + 0.2 + 5),
        ("claude-opus-5-5", 4 + 20 + 0.2 + 5),
        ("claude-opus-5-6[1m]", 4 + 20 + 0.2 + 5),
        ("claude-opus-4-8", 5 + 25 + 0.5 + 6.25),
        ("claude-sonnet-5-6", 2 + 10 + 0.2 + 2.5),
        ("claude-sonnet-5-5", 2 + 10 + 0.2 + 2.5),
        ("claude-sonnet-4-6", 3 + 15 + 0.3 + 3.75),
        ("claude-unknown-9", 1 + 5 + 0.1 + 1.25),
    ],
)
def test_turn_is_priced_at_its_family_rates(bridge: ModuleType, model: str, cost: float) -> None:
    tracker = bridge.UsageTracker()
    tracker.model = model
    tracker.note({"type": "assistant", "message": {"id": "m1", "usage": _USAGE}})
    partial = tracker.take_partial()
    assert partial is not None
    assert partial["costUsd"] == pytest.approx(cost)
