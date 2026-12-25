"""Conversations on one real shared worker, picked up together when it or its bridge dies.

The stack of ``test_shared_acp_worker``, with the turns opened as the runner opens them.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import sys
from typing import Any

import pytest

from omnigent.runner.turn_pickup import TurnPickups
from tests._helpers.polling import poll_until_async
from tests.runner.test_shared_acp_worker import (  # noqa: F401 — cloud and stack are fixtures
    Stack,
    Turn,
    _message,
    cloud,
    stack,
)

# Real workers and bridges.
pytestmark = [
    pytest.mark.skipif(sys.platform != "linux", reason="reads /proc"),
    pytest.mark.slow,
    pytest.mark.asyncio,
]


class PickedUpTurn(Turn):
    """A turn opened through :class:`TurnPickups`; its message has an item id."""

    lost = 0

    def _on_lost(self) -> None:
        self.lost += 1

    async def _read(self, text: str, env_changes: dict[str, Any]) -> None:
        manager, conversation = self._stack.manager, self.conversation
        env = self._stack.env(conversation, **env_changes)
        client = await manager.get_client(conversation, "acp", env=env)
        history = self._stack.history.setdefault(conversation, [])
        item = {"id": f"item-{conversation}-{len(history)}"}
        history.append({**_message("user", f"[{conversation}] {text}"), **item})
        url = f"/v1/sessions/{conversation}/events"
        body = {"type": "message", "role": "user", "model": "agent", "content": history}
        try:
            async with TurnPickups(manager).stream(
                conversation,
                "acp",
                client,
                url,
                json=body,
                env=env,
                owned=lambda: True,
                interrupted=lambda: False,
                on_lost=self._on_lost,
            ) as response:
                async for frame in response.aiter_text():
                    if "data: {" in frame:
                        event = json.loads(frame.partition("data: ")[2])
                        await self._take(event, response.client, url)
        except Exception as exc:
            await self._take({"type": "broken", "error": repr(exc)}, client, url)
        if self.output:
            history.append(_message("assistant", self.output))


@pytest.mark.parametrize("victim", ["worker", "bridge"])
async def test_conversations_of_one_dead_worker_all_go_on_in_one_new_one(
    stack: Stack,  # noqa: F811
    victim: str,
) -> None:
    turns = [PickedUpTurn(stack, name, "WORK") for name in ("a", "b", "c", "d")]
    for turn in turns:
        await turn.started()
    (pid,) = stack.bridges() if victim == "bridge" else stack.workers()

    os.kill(pid, signal.SIGKILL)

    for turn in turns:
        stack.cloud.finish(stack.cloud.session_of(turn.conversation), "finished meanwhile")
    for turn in turns:
        assert await turn.end() == "response.completed", turn.events
        cloud_id = stack.cloud.session_of(turn.conversation)
        assert turn.output.count("finished meanwhile") == 1
        assert turn.output.count(f"claude.ai/code/{cloud_id}") == 1
        assert turn.lost == 1
        prompts = [e for e in stack.cloud.events[cloud_id] if e["payload"].get("type") == "user"]
        assert len(prompts) == 1
    assert len(stack.cloud.created) == 4
    assert len(stack.workers()) == 1 and len(stack.bridges()) == 1
    # What was picked up is a turn like any other for the reaper: it is running.
    assert set(stack.manager._in_flight_response_ids) == {*"abcd"}


async def test_only_a_death_is_picked_up_not_an_exit_that_was_asked_for(
    stack: Stack,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    released, respawned = (PickedUpTurn(stack, name, "WORK") for name in ("a", "b"))
    going = PickedUpTurn(stack, "c", "WORK")
    for turn in (released, respawned, going):
        await turn.started()

    await stack.manager.release("a")
    await stack.manager.get_client(
        "b", "acp", env=stack.env("b", permission_mode="bypassPermissions")
    )
    assert await released.end() == "broken" and await respawned.end() == "broken"
    assert released.lost == respawned.lost == 0

    stack.cloud.finish(stack.cloud.session_of("c"), "done")
    assert await going.end() == "response.completed" and going.lost == 0

    for name in ("b", "c"):  # the last one out ends the worker, so the next has the new setting
        await stack.manager.release(name)
    monkeypatch.setenv("CLAUDE_CLOUD_IDLE_EXIT_S", "1")
    idle = PickedUpTurn(stack, "d", "SAY")
    assert await idle.end() == "response.completed"
    client = stack.manager.registered_client("d")
    await poll_until_async(lambda: stack.manager.worker_released("d"), timeout_s=30)
    assert not await stack.manager.shared_worker_died("d", client)


async def test_a_turn_dies_with_the_manager_that_shuts_down(stack: Stack) -> None:  # noqa: F811
    turn = PickedUpTurn(stack, "a", "WORK")
    await turn.started()
    await asyncio.wait_for(stack.manager.shutdown(), 30)
    assert await turn.end() == "broken" and turn.lost == 0
    assert stack.workers() == []
