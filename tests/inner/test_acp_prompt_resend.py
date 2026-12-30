"""When a prompt may go to a shared ACP agent again, and how the agent's death is reported."""

from __future__ import annotations

import asyncio
import os
import signal
import sys
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

from omnigent.inner.acp_executor import AcpAgentConfig, AcpExecutor
from omnigent.inner.acp_shared_process import SharedAgentProcesses
from omnigent.inner.executor import (
    SHARED_AGENT_LOST_CODE,
    ExecutorError,
    PromptResendable,
    TextChunk,
    TurnComplete,
)

pytestmark = pytest.mark.asyncio

# Echoes each prompt's _meta. What it does by itself is named by its arguments: "knows" declares
# the pickup capability, "ask" requests a permission, "die-on:<method>" exits on that request.
_AGENT = """
import json, os, sys
def out(**m): print(json.dumps({"jsonrpc": "2.0", **m}), flush=True)
for line in sys.stdin:
    m = json.loads(line)
    method, mid = m.get("method"), m.get("id")
    if f"die-on:{method}" in sys.argv:
        os._exit(3)
    if method == "initialize":
        caps = {"omnigentPromptPickup": True} if "knows" in sys.argv else {}
        out(id=mid, result={"protocolVersion": 1, "agentCapabilities": caps})
    elif method == "session/new":
        out(id=mid, result={"sessionId": "s1"})
    elif method == "session/prompt":
        text = json.dumps([m["params"]["_meta"], os.getpid()])
        chunk = {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}}
        out(method="session/update", params={"sessionId": "s1", "update": chunk})
        if "ask" in sys.argv:
            option = {"optionId": "y", "name": "Yes", "kind": "allow_once"}
            call = {"toolCallId": "t", "title": "Bash", "kind": "execute"}
            call["rawInput"] = {"command": "ls"}
            params = {"sessionId": "s1", "toolCall": call, "options": [option]}
            out(id="ask-1", method="session/request_permission", params=params)
        elif "wait" not in sys.argv:
            out(id=mid, result={"stopReason": "end_turn"})
"""


@asynccontextmanager
async def _executor(tmp_path: Path, *does: str, shared: bool = True) -> AsyncIterator[AcpExecutor]:
    script = tmp_path / "agent.py"
    script.write_text(_AGENT)
    executor = AcpExecutor(
        AcpAgentConfig(command=" ".join([sys.executable, str(script), *does]), omnigent_mcp=False),
        cwd=str(tmp_path),
        open_shared_process=SharedAgentProcesses().open if shared else None,
    )
    executor.note_conversation("conv_a")
    try:
        yield executor
    finally:
        await executor.close()


async def _turn(
    executor: AcpExecutor,
    item: str | None = "item-1",
    on_text: Callable[[str], None] = lambda _: None,
) -> list[Any]:
    messages: list[Any] = [{"role": "user", "content": "hi", "input_item_id": item}]
    events = []
    async for event in executor.run_turn(messages, [], ""):
        events.append(event)
        if isinstance(event, TextChunk):
            on_text(event.text)
    return events


def _allowed(events: list[Any]) -> list[bool]:
    return [event.allowed for event in events if isinstance(event, PromptResendable)]


def _kill(text: str) -> None:
    os.kill(int(text.rsplit(" ", 1)[1].rstrip("]")), signal.SIGKILL)


@pytest.mark.parametrize(
    ("does", "item", "cold", "warm"),
    [
        (["knows"], "item-1", [True], [True]),
        ([], "item-1", [True, False], [False, False]),  # it would run the prompt twice
        (["knows"], None, [True, False], [False, False]),  # nothing to know it by
    ],
)
async def test_a_prompt_may_go_again_until_the_agent_has_it_or_if_it_would_know_it(
    tmp_path: Path, does: list[str], item: str | None, cold: list[bool], warm: list[bool]
) -> None:
    async with _executor(tmp_path, *does) as executor:
        assert _allowed(await _turn(executor, item)) == cold
        assert _allowed(await _turn(executor, item)) == warm


async def test_an_agent_of_one_conversation_is_told_and_says_nothing_new(tmp_path: Path) -> None:
    async with _executor(tmp_path, shared=False) as executor:
        events = await _turn(executor)
        assert _allowed(events) == []
        assert '{"ai.omnigent/inputItemId": "item-1"}' in events[0].text


@pytest.mark.parametrize(("does", "shared"), [(["knows"], False), (["knows"], True), ([], True)])
async def test_an_agent_that_is_shared_or_knows_prompts_is_told_whose_they_are(
    tmp_path: Path, does: list[str], shared: bool
) -> None:
    async with _executor(tmp_path, *does, shared=shared) as executor:
        texts = [event.text for event in await _turn(executor) if isinstance(event, TextChunk)]
        assert '"ai.omnigent/sessionId": "conv_a"' in texts[0]


@pytest.mark.parametrize(
    ("does", "shared", "code"),
    [
        (["knows", "wait"], True, SHARED_AGENT_LOST_CODE),
        (["wait"], True, None),
        (["knows", "wait"], False, None),
    ],
)
async def test_the_death_of_an_agent_that_has_the_prompt_is_named_if_it_can_go_again(
    tmp_path: Path, does: list[str], shared: bool, code: str | None
) -> None:
    async with _executor(tmp_path, *does, shared=shared) as executor:
        events = await _turn(executor, on_text=_kill)
    error = events[-1]
    assert isinstance(error, ExecutorError) and error.code == code
    assert "ACP subprocess closed stdout" in error.message


async def test_the_death_of_a_shared_agent_ends_the_wait_for_it_at_once(tmp_path: Path) -> None:
    async with _executor(tmp_path, "knows", "wait") as executor:
        async with asyncio.timeout(1.5):  # its poll is every 2 s
            await _turn(executor, on_text=_kill)


@pytest.mark.parametrize("method", ["initialize", "session/new"])
@pytest.mark.parametrize("shared", [True, False])
async def test_a_death_before_the_prompt_can_always_be_replaced(
    tmp_path: Path, method: str, shared: bool
) -> None:
    async with _executor(tmp_path, f"die-on:{method}", shared=shared) as executor:
        events = await _turn(executor)
    assert isinstance(events[-1], ExecutorError)
    assert events[-1].code == (SHARED_AGENT_LOST_CODE if shared else None)


@pytest.mark.parametrize("shared", [True, False])
async def test_a_prompt_that_meets_a_closed_pipe_breaks_the_turn_only_for_an_own_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shared: bool
) -> None:
    async with _executor(tmp_path, "knows", shared=shared) as executor:
        await _turn(executor)

        async def closed(_: object) -> None:
            raise ConnectionResetError("closed")

        monkeypatch.setattr(executor, "_send", closed)
        if shared:
            assert (await _turn(executor))[-1].code == SHARED_AGENT_LOST_CODE
        else:
            with pytest.raises(ConnectionResetError):
                await _turn(executor)


async def test_the_next_turn_after_a_death_runs_in_a_new_process(tmp_path: Path) -> None:
    async with _executor(tmp_path, "knows") as executor:
        pids = []
        for _ in range(2):
            events = await _turn(executor)
            assert isinstance(events[-1], TurnComplete)
            pids.append(executor._proc.agent.process.pid)  # type: ignore[union-attr]
            _kill(f"x {pids[-1]}]")
            await executor._proc.wait()  # type: ignore[union-attr]
        assert pids[0] != pids[1]


@pytest.mark.parametrize("answer_after", [True, False])
async def test_a_death_under_an_open_card_ends_the_turn_and_the_card(
    tmp_path: Path, answer_after: bool
) -> None:
    asked, ended = asyncio.Event(), []

    async def card(*_: object) -> bool:
        asked.set()
        try:
            if answer_after:  # the answer comes before the death is seen
                executor._proc.agent.ended = True  # type: ignore[union-attr]
                return True
            await asyncio.Event().wait()
        finally:
            ended.append("card")
        return False

    async with _executor(tmp_path, "knows", "ask") as executor:
        executor._elicitation_handler = card  # type: ignore[assignment]
        turn = asyncio.create_task(_turn(executor))
        await asked.wait()
        if not answer_after:
            _kill(f"x {executor._proc.agent.process.pid}]")  # type: ignore[union-attr]
        events = await asyncio.wait_for(turn, 5)
    assert ended == ["card"]
    assert isinstance(events[-1], ExecutorError) and events[-1].code == SHARED_AGENT_LOST_CODE


async def test_a_turn_given_up_under_an_open_card_leaves_no_card(tmp_path: Path) -> None:
    asked, ended = asyncio.Event(), asyncio.Event()

    async def card(*_: object) -> bool:
        asked.set()
        try:
            await asyncio.Event().wait()
        finally:
            ended.set()
        return False

    async with _executor(tmp_path, "knows", "ask") as executor:
        executor._elicitation_handler = card  # type: ignore[assignment]
        turn = asyncio.create_task(_turn(executor))
        await asked.wait()
        turn.cancel()
        with pytest.raises(asyncio.CancelledError):
            await turn
        assert ended.is_set()
