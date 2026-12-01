"""sys_compact schedules the session's own compaction for after its turn, then can resume it."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from typing import Any

import httpx
import pytest

from omnigent.runner import self_control
from omnigent.runner.session_compact import (
    COMPACT_HARNESSES,
    COMPACT_INSTRUCTION_HARNESSES,
    RESUME_PREFIX,
    CompactTiming,
    execute_compact,
)
from omnigent.runner.tool_dispatch import build_native_relay_tool_schemas, execute_tool
from omnigent.spec.types import AgentSpec
from omnigent.tools.manager import ToolManager

_FAST = CompactTiming(poll_s=0.001, cap_s=0.05, fallback_s=0.001)


class _Server:
    """A fake Omnigent server: scripted status polls, compaction items and a recorded event log."""

    def __init__(
        self,
        statuses: list[str] | None = None,
        *,
        compact_status: int = 200,
        item_after_compact: bool = True,
    ) -> None:
        self.statuses = statuses or ["idle"]
        self.compact_status = compact_status
        self.item_after_compact = item_after_compact
        self.log: list[tuple[str, Any]] = []
        self._compacted = False
        self.client = httpx.AsyncClient(
            transport=httpx.MockTransport(self._handle), base_url="http://test"
        )

    def _handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path.endswith("/items"):
            self.log.append(("items", None))
            has_item = self._compacted and self.item_after_compact
            return httpx.Response(200, json={"data": [{"id": "cmp_1"}] if has_item else []})
        if request.method == "GET":
            status = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
            self.log.append(("status", status))
            return httpx.Response(200, json={"id": "conv_1", "status": status})
        body = json.loads(request.content)
        self.log.append(("event", body))
        if body["type"] == "compact":
            self._compacted = True
            return httpx.Response(self.compact_status, json={"queued": False})
        return httpx.Response(202, json={"queued": False})

    @property
    def events(self) -> list[dict[str, Any]]:
        return [entry for kind, entry in self.log if kind == "event"]


@pytest.fixture(autouse=True)
def _clean_pending() -> Iterator[None]:
    yield
    for task in list(self_control._pending.values()):
        task.cancel()
    self_control._pending.clear()


async def _call(server: _Server, harness: str, timing: CompactTiming = _FAST, **args: Any) -> dict:
    out = json.loads(
        await execute_compact(args, server.client, "conv_1", harness, timing=timing, poll_s=0.001)
    )
    await asyncio.gather(*list(self_control._pending.values()), return_exceptions=True)
    return out


async def test_the_supported_harnesses_are_pinned() -> None:
    assert COMPACT_HARNESSES == {
        "claude-native",
        "claude-sdk",
        "codex-native",
        "opencode-native",
        "cursor-native",
        "pi-native",
        "hermes-native",
        "qwen-native",
        "devin-native",
    }
    assert COMPACT_INSTRUCTION_HARNESSES == {"claude-native", "claude-sdk"}


@pytest.mark.parametrize("harness", ["claude-native", "claude-sdk"])
async def test_nothing_is_sent_until_the_session_has_been_idle_twice(harness: str) -> None:
    server = _Server(["running", "running", "idle", "idle"])

    answer = await _call(server, harness, instructions="keep   the\nplan")

    assert answer == {
        "scheduled": True,
        "harness": harness,
        "runs": "after_turn",
        "instructions_applied": True,
        "resume_scheduled": False,
        "replaced_pending": False,
    }
    assert server.log == [
        ("status", "running"),
        ("status", "running"),
        ("status", "idle"),
        ("status", "idle"),
        ("event", {"type": "compact", "data": {"instructions": "keep the plan"}}),
    ]


@pytest.mark.parametrize("harness", sorted(COMPACT_HARNESSES - COMPACT_INSTRUCTION_HARNESSES))
async def test_a_harness_without_a_focus_argument_compacts_and_says_so(harness: str) -> None:
    server = _Server()

    answer = await _call(server, harness, instructions="keep the plan")

    assert answer["scheduled"] is True
    assert answer["instructions_applied"] is False
    assert server.events == [{"type": "compact", "data": {}}]


@pytest.mark.parametrize(
    "harness", ["antigravity-native", "acp", "claude-code-sdk", "omnigent", None]
)
async def test_a_harness_with_no_compaction_command_is_refused_and_nothing_is_sent(
    harness: str | None,
) -> None:
    server = _Server()

    answer = json.loads(
        await execute_compact({"resume": "go on"}, server.client, "conv_1", harness)
    )

    assert answer["scheduled"] is False
    assert answer["supported"] is False
    assert "Nothing was scheduled" in answer["error"]
    assert server.log == []
    assert self_control._pending == {}


async def test_resume_is_sent_once_a_new_compaction_item_exists() -> None:
    server = _Server()

    answer = await _call(server, "claude-native", resume="Start task B: fix the login test")

    assert answer["resume_scheduled"] is True
    assert server.events == [
        {"type": "compact", "data": {}},
        {
            "type": "message",
            "data": {
                "role": "user",
                "content": [
                    {
                        "type": "input_text",
                        "text": RESUME_PREFIX + "Start task B: fix the login test",
                    }
                ],
            },
        },
    ]
    assert ("items", None) in server.log
    # The resume never starts with a slash or bang, which a terminal would run as a command.
    assert RESUME_PREFIX[0] not in "/!"


async def test_resume_on_a_harness_that_records_no_item_waits_a_quiet_time_instead() -> None:
    server = _Server()

    await _call(server, "codex-native", resume="go on")

    assert [e["type"] for e in server.events] == ["compact", "message"]
    # No item is looked up at all, neither the baseline nor a new one.
    assert all(kind != "items" for kind, _ in server.log)


async def test_resume_is_still_sent_when_the_compact_event_is_refused() -> None:
    server = _Server(compact_status=503)

    await _call(server, "claude-native", resume="go on")

    assert [e["type"] for e in server.events] == ["compact", "message"]
    # Compaction never started, so nothing waits for a new item: only the baseline lookup ran.
    assert server.log.count(("items", None)) == 1


async def test_resume_is_still_sent_when_no_compaction_item_ever_appears() -> None:
    server = _Server(item_after_compact=False)

    await _call(server, "claude-sdk", resume="go on")

    assert [e["type"] for e in server.events] == ["compact", "message"]


async def test_no_resume_means_no_message_and_blank_resume_counts_as_none(
    caplog: pytest.LogCaptureFixture,
) -> None:
    server = _Server()

    answer = await _call(server, "claude-native", resume="   ")

    assert answer["resume_scheduled"] is False
    assert [e["type"] for e in server.events] == ["compact"]
    assert server.log.count(("items", None)) == 0
    assert "failed" not in caplog.text


async def test_a_second_call_before_the_boundary_replaces_the_first() -> None:
    server = _Server(["running", "running", "idle"])

    first = json.loads(
        await execute_compact(
            {"instructions": "old"}, server.client, "conv_1", "claude-native", poll_s=0.001
        )
    )
    second = await _call(server, "claude-native", instructions="new")

    assert first["replaced_pending"] is False
    assert second["replaced_pending"] is True
    assert server.events == [{"type": "compact", "data": {"instructions": "new"}}]


@pytest.mark.parametrize(
    ("args", "fragment"),
    [
        ({"resume": "x" * 8001}, "resume must be at most 8000"),
        ({"instructions": "x" * 2001}, "instructions must be at most 2000"),
        ({"resume": 5}, "resume must be a string"),
    ],
)
async def test_bad_arguments_are_refused_before_anything_is_scheduled(
    args: dict[str, Any], fragment: str
) -> None:
    server = _Server()

    answer = json.loads(await execute_compact(args, server.client, "conv_1", "claude-native"))

    assert fragment in answer["error"]
    assert server.log == []


def test_the_tool_is_advertised_to_every_agent_and_to_native_harnesses() -> None:
    names = {
        s["function"]["name"] for s in ToolManager(AgentSpec(spec_version=1)).get_tool_schemas()
    }
    assert "sys_compact" in names
    for spec in (AgentSpec(spec_version=1), None):
        assert "sys_compact" in {s["name"] for s in build_native_relay_tool_schemas(spec)}


async def test_the_dispatcher_runs_the_tool_for_the_sessions_own_harness() -> None:
    server = _Server(["running"])
    spec = AgentSpec(spec_version=1)

    output = await execute_tool(
        tool_name="sys_compact",
        arguments=json.dumps({"instructions": "keep the plan"}),
        server_client=server.client,
        conversation_id="conv_1",
        agent_spec=spec,
        effective_harness="claude-native",
    )
    refused = await execute_tool(
        tool_name="sys_compact",
        arguments="{}",
        server_client=server.client,
        conversation_id="conv_1",
        agent_spec=spec,
        effective_harness="antigravity-native",
    )

    assert json.loads(output)["scheduled"] is True
    assert json.loads(refused)["supported"] is False


def test_every_instruction_harness_can_compact() -> None:
    assert COMPACT_INSTRUCTION_HARNESSES <= COMPACT_HARNESSES
