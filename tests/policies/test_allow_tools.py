"""Tests for ``safety.allow_tools`` builtin policy factory."""

from __future__ import annotations

import pytest

from omnigent.policies.builtins.safety import allow_tools
from omnigent.policies.registry import (
    is_registered_handler,
    load_registry,
    validate_factory_params,
)
from omnigent.policies.schema import PolicyEvent
from tests.policies.builtins.helpers import tool_call_event as tc


def test_allows_exact_and_glob_matches_and_denies_others() -> None:
    policy = allow_tools(["Read", "mcp__github__get_*"], deny_reason="Only read tools permitted")

    assert policy(tc("Read", {})) == {"result": "ALLOW"}
    assert policy(tc("mcp__github__get_issue", {})) == {"result": "ALLOW"}

    # Case-sensitive matching via fnmatchcase.
    assert policy(tc("read", {})) == {"result": "DENY", "reason": "Only read tools permitted"}
    assert policy(tc("Bash", {})) == {"result": "DENY", "reason": "Only read tools permitted"}
    assert policy(tc("mcp__github__create_issue", {})) == {
        "result": "DENY",
        "reason": "Only read tools permitted",
    }


def test_default_deny_reason_names_the_tool() -> None:
    policy = allow_tools(("Read", "Grep"))
    result = policy(tc("Write", {}))
    assert result["result"] == "DENY"
    assert "Write" in result["reason"]


def test_non_tool_call_events_are_allowed() -> None:
    policy = allow_tools(["Read"])
    for event_type in ("request", "response", "tool_result", "llm_request", "llm_response"):
        event: PolicyEvent = {"type": event_type, "data": {"name": "Bash"}}
        assert policy(event) == {"result": "ALLOW"}


@pytest.mark.parametrize(
    "bad_allowed", [[], (), set(), "Read", b"Read", None, [""], ["Read", ""], [1]]
)
def test_invalid_allowed_raises_value_error(bad_allowed: object) -> None:
    with pytest.raises(ValueError, match="non-empty collection"):
        allow_tools(bad_allowed)  # type: ignore[arg-type]


def test_allow_tools_is_registered_in_policy_registry() -> None:
    load_registry()
    handler = "omnigent.policies.builtins.safety.allow_tools"
    assert is_registered_handler(handler) is True
    assert validate_factory_params(handler, {"allowed": ["Read", "svc__*"]}) is None
    assert (
        validate_factory_params(
            handler, {"allowed": ["Read"], "deny_reason": "Restricted tool surface"}
        )
        is None
    )
    assert validate_factory_params(handler, {"allowed": "Read"}) is not None
