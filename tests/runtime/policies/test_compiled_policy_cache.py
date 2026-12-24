"""Compiled policy specs are reused; what they decide from is read every time."""

from __future__ import annotations

from typing import Any

import pytest

from omnigent.policies import function as function_module
from omnigent.policies.types import EvaluationContext
from omnigent.runtime.policies import builder
from omnigent.runtime.policies.builder import build_policy_engine
from omnigent.spec.types import (
    AgentSpec,
    FunctionPolicySpec,
    FunctionRef,
    GuardrailsSpec,
    Phase,
    PolicyAction,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

_SAFETY = "omnigent.policies.builtins.safety"


@pytest.fixture()
def compiles(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    builder._COMPILED_POLICY_CACHE.clear()
    seen: list[str] = []
    real = builder.compile_function_policy

    def compile_function_policy(spec: FunctionPolicySpec, target: object) -> Any:
        seen.append(spec.name)
        return real(spec, target)

    monkeypatch.setattr(builder, "compile_function_policy", compile_function_policy)
    return seen


def _spec(path: str, arguments: dict[str, Any], name: str = "gate") -> AgentSpec:
    policy = FunctionPolicySpec(
        name=name, on=None, function=FunctionRef(path=path, arguments=arguments)
    )
    return AgentSpec(spec_version=1, name="a", guardrails=GuardrailsSpec(policies=[policy]))


async def _decide(
    spec: AgentSpec, session_id: str, store: SqlAlchemyConversationStore
) -> PolicyAction:
    engine = build_policy_engine(spec=spec, conversation_id=session_id, conversation_store=store)
    context = EvaluationContext(
        phase=Phase.TOOL_CALL, content={"name": "t", "arguments": {}}, tool_name="t"
    )
    return (await engine.evaluate(context, read_only=True)).action


async def test_session_state_changed_between_calls_is_enforced(
    conversation_store: SqlAlchemyConversationStore, compiles: list[str]
) -> None:
    session_id = conversation_store.create_conversation().id
    spec = _spec(f"{_SAFETY}.max_tool_calls_per_session", {"limit": 2})

    assert await _decide(spec, session_id, conversation_store) == PolicyAction.ALLOW
    compiled_once = list(compiles)
    conversation_store.set_session_state(session_id, {"_policy_tool_call_count": 2})

    assert await _decide(spec, session_id, conversation_store) == PolicyAction.DENY
    assert "gate" in compiled_once
    assert compiles == compiled_once


async def test_spent_budget_between_calls_is_enforced(
    conversation_store: SqlAlchemyConversationStore, compiles: list[str]
) -> None:
    session_id = conversation_store.create_conversation().id
    spec = _spec("omnigent.policies.builtins.cost.cost_budget", {"max_cost_usd": 1.0})

    assert await _decide(spec, session_id, conversation_store) == PolicyAction.ALLOW
    compiled_once = list(compiles)
    conversation_store.set_session_usage(session_id, {"total_cost_usd": 5.0})

    assert await _decide(spec, session_id, conversation_store) != PolicyAction.ALLOW
    assert compiles == compiled_once


def test_factory_state_is_not_shared_between_builds(
    conversation_store: SqlAlchemyConversationStore,
    compiles: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_id = conversation_store.create_conversation().id
    built: list[object] = []

    def factory() -> Any:
        def evaluate(event: object) -> dict[str, str]:
            return {"result": "ALLOW"}

        built.append(evaluate)
        return evaluate

    monkeypatch.setattr(function_module, "_resolve_dotted_path", lambda path: factory)
    monkeypatch.setattr(builder, "resolve_handler", lambda spec: factory)
    spec = _spec("x.factory", {})

    for _ in range(2):
        build_policy_engine(
            spec=spec, conversation_id=session_id, conversation_store=conversation_store
        )

    assert compiles.count("gate") == 1
    assert len({id(evaluator) for evaluator in built}) == len(built) >= 2


def test_edited_policy_compiles_again(
    conversation_store: SqlAlchemyConversationStore, compiles: list[str]
) -> None:
    session_id = conversation_store.create_conversation().id
    for limit in (1, 2):
        build_policy_engine(
            spec=_spec(f"{_SAFETY}.max_tool_calls_per_session", {"limit": limit}),
            conversation_id=session_id,
            conversation_store=conversation_store,
        )

    assert compiles.count("gate") == 2
