"""Tests for the ``ask_on_tools`` safety builtin: ASK on tool-name patterns."""

from __future__ import annotations

import pytest

from omnigent.policies.builtins.safety import ask_on_tools
from omnigent.policies.schema import PolicyEvent
from tests.policies.builtins.helpers import tool_call_event as tc


def test_asks_only_for_matching_tool_calls() -> None:
    policy = ask_on_tools(["svc__*"], reason="Private search")
    assert policy(tc("svc__read", {})) == {"result": "ASK", "reason": "Private search"}
    assert policy(tc("svc2__read", {}))["result"] == "ALLOW"
    assert policy(tc("other", {}))["result"] == "ALLOW"
    assert policy(tc("SVC__read", {}))["result"] == "ALLOW"
    not_a_call: PolicyEvent = {"type": "tool_result", "data": {"name": "svc__read"}}
    assert policy(not_a_call)["result"] == "ALLOW"


def test_default_reason_names_the_tool() -> None:
    result = ask_on_tools(["a", "svc__*"])(tc("svc__read", {}))
    assert result["result"] == "ASK"
    assert "svc__read" in result["reason"]


@pytest.mark.parametrize("patterns", [[], "svc__*", None, [""], [1]])
def test_refuses_bad_patterns(patterns: object) -> None:
    with pytest.raises(ValueError, match="non-empty list"):
        ask_on_tools(patterns)  # type: ignore[arg-type]
