"""Successful code-mode ``repl(wait=...)`` polls are not a retry loop."""

from __future__ import annotations

from typing import Any

import pytest

from omnigent.server.burn_rate_monitor import (
    InMemoryBurnRateBackend,
    ToolCallSample,
    hash_tool_arguments,
    hash_tool_output,
    is_wait_poll,
)

REPL = "mcp__code-mode__repl"


def _run(
    arguments: Any, *, name: str = REPL, is_error: bool | None = False, calls: int = 10
) -> tuple[int, int]:
    """Record identical calls with identical outputs; return (identical, errors)."""
    backend = InMemoryBurnRateBackend(clock=lambda: 2_000_000.0)
    for idx in range(calls):
        backend.record_tool_call(
            ToolCallSample(
                "s",
                "r",
                name,
                hash_tool_arguments(arguments),
                f"c{idx}",
                is_wait_poll=is_wait_poll(name, arguments),
            )
        )
        if is_error is not None:
            backend.record_tool_call(
                ToolCallSample(
                    "s",
                    "r",
                    "",
                    "",
                    f"c{idx}",
                    is_error=is_error,
                    output_hash=hash_tool_output("ok"),
                )
            )
    snap = backend.snapshot_session("r", 600, 120)
    assert snap is not None
    return snap.retry.identical_calls, snap.retry.consecutive_errors


@pytest.mark.parametrize(
    "arguments",
    ['{"wait": 3}', {"wait": 3, "seconds": 60}, '{"wait": 3, "timeout": 0}'],
)
def test_successful_wait_polls_are_not_identical_calls(arguments: Any) -> None:
    assert _run(arguments) == (0, 0)


def test_failing_wait_polls_still_count() -> None:
    assert _run('{"wait": 3}', is_error=True) == (10, 10)


def test_unanswered_wait_polls_still_count() -> None:
    assert _run('{"wait": 3}', is_error=None) == (10, 0)


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        (REPL, '{"code": "1"}'),
        (REPL, '{"code": "1", "wait": 3}'),
        (REPL, '{"cancel": 3}'),
        (REPL, "{}"),
        (REPL, '{"seconds": 60}'),
        (REPL, "not json"),
        (REPL, None),
        ("bash", '{"wait": 3}'),
    ],
)
def test_other_successful_repeats_still_count(name: str, arguments: Any) -> None:
    assert _run(arguments, name=name) == (10, 0)
