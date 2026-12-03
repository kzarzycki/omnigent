"""Parsing and matching of the server's model and effort block list."""

from __future__ import annotations

from typing import Any

import pytest

from omnigent.errors import OmnigentError
from omnigent.server import model_block_list
from omnigent.server.model_block_list import parse_model_block_list

CATALOG = [
    {"id": "opus", "model": "fixture-model-opus", "isDefault": True},
    {
        "id": "fixture-model-mini",
        "defaultReasoningEffort": "max",
        "supportedReasoningEfforts": [{"reasoningEffort": "low"}, {"reasoningEffort": "max"}],
    },
]


@pytest.mark.parametrize("config", [None, {}, {"blocked_models": [], "blocked_efforts": None}])
def test_unset_lists_change_nothing(config: dict[str, Any] | None) -> None:
    block_list = parse_model_block_list(config)

    assert not block_list
    assert block_list.filter_model_options(CATALOG) == CATALOG
    assert block_list.allowed_efforts(["low", "max"]) == ["low", "max"]
    block_list.refuse_blocked(model="fixture-model-opus", effort="max")


def test_entries_match_without_case_or_context_window_suffix() -> None:
    block_list = parse_model_block_list(
        {"blocked_models": ["Fixture-Model-Opus[1m]", 7, ""], "blocked_efforts": "XHIGH, max"}
    )

    assert block_list.models == {"fixture-model-opus"}
    assert block_list.efforts == {"xhigh", "max"}
    assert block_list.model_blocked("fixture-model-opus[200k]")
    assert not block_list.model_blocked("fixture-model-opus-2")
    assert block_list.allowed_efforts(["low", "xhigh", "max"]) == ["low"]


def test_picker_rows_drop_blocked_models_and_efforts() -> None:
    block_list = parse_model_block_list(
        {"blocked_models": ["fixture-model-opus"], "blocked_efforts": ["max"]}
    )

    assert block_list.filter_model_options(CATALOG) == [
        {"id": "fixture-model-mini", "supportedReasoningEfforts": [{"reasoningEffort": "low"}]}
    ]


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        (
            {"model": "fixture-model-opus"},
            "Model 'fixture-model-opus' is blocked by the server setting 'blocked_models'",
        ),
        (
            {"effort": "max"},
            "Reasoning effort 'max' is blocked by the server setting 'blocked_efforts'",
        ),
    ],
)
def test_refusal_names_the_entry_and_the_setting(kwargs: dict[str, str], message: str) -> None:
    block_list = parse_model_block_list(
        {"blocked_models": ["fixture-model-opus"], "blocked_efforts": ["max"]}
    )

    with pytest.raises(OmnigentError, match=message):
        block_list.refuse_blocked(**kwargs)


class _Registry:
    def get(self, host_id: str) -> object | None:
        return object() if host_id == "host_fixture" else None


async def test_a_blocked_host_default_model_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """A start that names no model runs the harness default, so a blocked one refuses it."""
    asked: list[str] = []

    async def _host_options(**kwargs: Any) -> dict[str, Any]:
        asked.append(kwargs["harness"])
        return {"status": "ok", "models": CATALOG}

    monkeypatch.setattr(
        "omnigent.server.routes._host_model_options.request_host_model_options", _host_options
    )
    monkeypatch.setattr(
        model_block_list,
        "_current",
        parse_model_block_list({"blocked_models": ["fixture-model-opus"]}),
    )
    start = {
        "host_registry": _Registry(),
        "host_id": "host_fixture",
        "harness": "claude-native",
        "spec": None,
        "inference_snapshot": None,
        "reasoning_effort": None,
    }

    with pytest.raises(OmnigentError, match="'fixture-model-opus' is blocked"):
        await model_block_list.refuse_blocked_start_defaults(**start, model_override=None)
    assert asked == ["claude-native"]
    # A start that names an allowed model does not ask the host.
    await model_block_list.refuse_blocked_start_defaults(
        **start, model_override="fixture-model-mini"
    )
    assert asked == ["claude-native"]


@pytest.mark.parametrize(
    ("host_id", "answer"),
    [
        (None, None),
        ("host_fixture", {"status": "unsupported", "models": []}),
        ("host_fixture", {"status": "ok", "models": CATALOG[1:]}),
        ("host_fixture", TimeoutError()),
    ],
    ids=["no-host", "no-catalog", "no-default-row", "no-answer"],
)
async def test_a_start_whose_default_cannot_be_learned_is_refused(
    monkeypatch: pytest.MonkeyPatch, host_id: str | None, answer: Any
) -> None:
    """An unknown default might be a blocked one, so such a start must name its model."""

    async def _host_options(**_kwargs: Any) -> dict[str, Any]:
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(
        "omnigent.server.routes._host_model_options.request_host_model_options", _host_options
    )
    monkeypatch.setattr(
        model_block_list,
        "_current",
        parse_model_block_list({"blocked_models": ["fixture-model-opus"]}),
    )

    with pytest.raises(OmnigentError, match="Cannot tell whether the default model of harness "):
        await model_block_list.refuse_blocked_start_defaults(
            host_registry=_Registry(),
            host_id=host_id,
            harness="cursor-native",
            spec=None,
            inference_snapshot=None,
            model_override=None,
            reasoning_effort=None,
        )
    # Only a blocked model list makes the default matter.
    monkeypatch.setattr(
        model_block_list, "_current", parse_model_block_list({"blocked_efforts": ["max"]})
    )
    await model_block_list.refuse_blocked_start_defaults(
        host_registry=_Registry(),
        host_id=host_id,
        harness="cursor-native",
        spec=None,
        inference_snapshot=None,
        model_override=None,
        reasoning_effort=None,
    )


@pytest.mark.parametrize(
    ("blocked", "refused"), [("fixture-model-opus", False), ("fixture-model-mini", True)]
)
async def test_an_acp_agents_configured_default_decides_the_start(
    monkeypatch: pytest.MonkeyPatch, blocked: str, refused: bool
) -> None:
    """A default model the ACP agent declares is checked, not reported as unknown."""
    from omnigent.spec.types import AgentSpec, ExecutorSpec

    spec = AgentSpec(
        spec_version=1,
        name="acp-fixture",
        executor=ExecutorSpec(
            type="omnigent",
            config={"harness": "acp:fixture"},
        ),
    )
    monkeypatch.setattr(
        model_block_list, "_current", parse_model_block_list({"blocked_models": [blocked]})
    )
    monkeypatch.setattr(
        "omnigent.models.model_catalog._acp_launch_model", lambda _spec: "fixture-model-mini"
    )
    start = {
        "host_registry": None,
        "host_id": None,
        "harness": "acp",
        "spec": spec,
        "inference_snapshot": None,
        "model_override": None,
        "reasoning_effort": None,
    }
    if refused:
        with pytest.raises(OmnigentError, match="'fixture-model-mini' is blocked"):
            await model_block_list.refuse_blocked_start_defaults(**start)
    else:
        await model_block_list.refuse_blocked_start_defaults(**start)


async def test_an_unreadable_acp_default_is_refused_as_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failure reading the ACP agent's default must not escape the guard."""
    from omnigent.spec.types import AgentSpec, ExecutorSpec

    def _unreadable(_spec: Any) -> str:
        raise RuntimeError("malformed config")

    monkeypatch.setattr("omnigent.models.model_catalog._acp_launch_model", _unreadable)
    monkeypatch.setattr(
        model_block_list, "_current", parse_model_block_list({"blocked_models": ["fixture-model"]})
    )
    spec = AgentSpec(
        spec_version=1,
        name="acp-fixture",
        executor=ExecutorSpec(type="omnigent", config={"harness": "acp:fixture"}),
    )
    with pytest.raises(OmnigentError, match="Cannot tell whether the default model"):
        await model_block_list.refuse_blocked_start_defaults(
            host_registry=None,
            host_id=None,
            harness="acp",
            spec=spec,
            inference_snapshot=None,
            model_override=None,
            reasoning_effort=None,
        )


@pytest.mark.parametrize(
    ("pattern", "model", "blocked"),
    [
        ("claude-*-4-*", "claude-opus-4-1", True),
        ("claude-*-4-*", "Claude-Sonnet-4-5[1m]", True),
        ("claude-*-4-*", "claude-opus-5-0", False),
        ("gpt-5*", "GPT-5.2", True),
        ("gpt-5*", "gpt-4o", False),
        ("gemini-3*", "gemini-3-pro", True),
        ("claude-*-5-[0-4]*", "claude-opus-5-3", True),
        ("claude-*-5-[0-4]*", "claude-opus-5-5", False),
        ("claude-opus-4-?", "claude-opus-4-8[1m]", True),
        ("claude-opus-4-?", "claude-opus-4-10", False),
    ],
)
def test_glob_entries_block_matching_models(pattern: str, model: str, blocked: bool) -> None:
    block_list = parse_model_block_list({"blocked_models": [pattern]})

    assert block_list.model_blocked(model) is blocked
    assert block_list.filter_model_ids([model]) == ([] if blocked else [model])
    if blocked:
        with pytest.raises(OmnigentError, match="is blocked by the server setting"):
            block_list.refuse_blocked(model=model)
    else:
        block_list.refuse_blocked(model=model)


def test_glob_entry_keeps_its_character_class_and_exact_ids_still_lose_suffixes() -> None:
    block_list = parse_model_block_list({"blocked_models": ["Claude-*-5-[0-4]", "exact[1m]"]})

    assert block_list.models == {"claude-*-5-[0-4]", "exact"}
    assert block_list.model_blocked("exact[200k]")
    assert block_list.model_blocked("claude-opus-5-3")


def test_glob_entries_filter_picker_rows() -> None:
    block_list = parse_model_block_list({"blocked_models": ["fixture-model-*"]})

    assert block_list.filter_model_options(CATALOG) == []


def test_allowed_models_restrict_to_matching_models() -> None:
    block_list = parse_model_block_list({"allowed_models": ["Claude-*-5-*", "gpt-6"]})

    assert block_list
    assert block_list.allowed_models == {"claude-*-5-*", "gpt-6"}
    assert block_list.model_refused("claude-opus-4-1")
    assert not block_list.model_refused("claude-opus-5-1[1m]")
    assert not block_list.model_refused("GPT-6")
    assert block_list.filter_model_ids(["claude-opus-4-1", "claude-opus-5-1", "gpt-6[1m]"]) == [
        "claude-opus-5-1",
        "gpt-6[1m]",
    ]
    block_list.refuse_blocked(model="claude-opus-5-1")
    with pytest.raises(
        OmnigentError, match="matches no entry of the server setting 'allowed_models'"
    ):
        block_list.refuse_blocked(model="claude-opus-4-1")


def test_unset_allowed_models_allow_everything() -> None:
    block_list = parse_model_block_list({"allowed_models": [], "blocked_models": ["gpt-5*"]})

    assert not block_list.model_not_allowed("anything")
    assert block_list.model_blocked("gpt-5.2")


def test_blocked_models_win_over_allowed_models() -> None:
    block_list = parse_model_block_list(
        {"allowed_models": ["claude-*"], "blocked_models": ["claude-*-4-*"]}
    )

    assert not block_list.model_refused("claude-opus-5-1")
    assert block_list.model_refused("claude-opus-4-1")  # blocked although allowed
    assert block_list.model_refused("gpt-5")  # not allowed
    with pytest.raises(OmnigentError, match="is blocked by the server setting 'blocked_models'"):
        block_list.refuse_blocked(model="claude-opus-4-1")


def test_allowed_models_filter_picker_rows_by_the_model_that_runs() -> None:
    block_list = parse_model_block_list({"allowed_models": ["fixture-model-mini"]})

    kept = block_list.filter_model_options(CATALOG)

    assert [row["id"] for row in kept] == ["fixture-model-mini"]


async def test_allowed_models_refuse_a_start_whose_default_is_outside_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _host_options(**_kwargs: Any) -> dict[str, Any]:
        return {"status": "ok", "models": CATALOG}

    monkeypatch.setattr(
        "omnigent.server.routes._host_model_options.request_host_model_options", _host_options
    )
    monkeypatch.setattr(
        model_block_list,
        "_current",
        parse_model_block_list({"allowed_models": ["fixture-model-mini"]}),
    )
    start = {
        "host_registry": _Registry(),
        "host_id": "host_fixture",
        "harness": "claude-native",
        "spec": None,
        "inference_snapshot": None,
        "reasoning_effort": None,
    }

    with pytest.raises(OmnigentError, match="matches no entry"):
        await model_block_list.refuse_blocked_start_defaults(**start, model_override=None)
    await model_block_list.refuse_blocked_start_defaults(
        **start, model_override="fixture-model-mini"
    )


def test_a_blocked_model_outside_the_allowlist_is_reported_as_blocked() -> None:
    """A model both blocked and unallowed is refused naming the blocking setting."""
    block_list = parse_model_block_list(
        {"allowed_models": ["claude-*"], "blocked_models": ["gpt-5*"]}
    )

    with pytest.raises(OmnigentError, match="is blocked by the server setting 'blocked_models'"):
        block_list.refuse_blocked(model="gpt-5")


@pytest.mark.parametrize(
    ("config", "setting"),
    [
        ({"allowed_models": ["claude-*"]}, "allowed_models"),
        ({"blocked_models": ["gpt-*"]}, "blocked_models"),
    ],
)
async def test_an_unknown_default_names_the_setting_that_is_set(
    monkeypatch: pytest.MonkeyPatch, config: dict[str, Any], setting: str
) -> None:
    start = {
        "host_registry": None,
        "host_id": None,
        "harness": "claude-native",
        "spec": None,
        "inference_snapshot": None,
        "model_override": None,
        "reasoning_effort": None,
    }
    monkeypatch.setattr(model_block_list, "_current", parse_model_block_list(config))

    with pytest.raises(OmnigentError, match=f"setting '{setting}'"):
        await model_block_list.refuse_blocked_start_defaults(**start)
