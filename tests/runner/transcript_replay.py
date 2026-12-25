"""Replay a working Claude session's transcript against the runner's poll operations.

Shared by ``test_transcript_memory.py`` and runnable on its own to measure one
operation in a fresh process::

    python -m tests.runner.transcript_replay --operation poll --megabytes 40
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx

from omnigent.harnesses.claude_native import bridge, forwarder

SESSION_ID = "00000000-0000-4000-8000-000000000001"
MODEL = "claude-test-model"
_TOOL_RESULT_LINES = 600
_MIB = 1024 * 1024


def turn_records(turn: int) -> list[dict[str, Any]]:
    """One synthetic turn: a prompt, one response in two records, and its tool result."""
    previous = f"result-{turn - 1}" if turn else None
    common = {"sessionId": SESSION_ID, "timestamp": "2026-01-01T00:00:00.000Z"}
    response = {"role": "assistant", "id": f"msg-{turn}", "model": MODEL}
    tool_use = {
        "type": "tool_use",
        "id": f"toolu-{turn}",
        "name": "Agent" if turn % 50 == 0 else "Read",
        "input": {"file_path": f"file-{turn}.txt"},
    }
    return [
        {
            **common,
            "type": "user",
            "uuid": f"prompt-{turn}",
            "parentUuid": previous,
            "message": {"role": "user", "content": f"synthetic prompt {turn} \U0001f680"},
        },
        {
            **common,
            "type": "assistant",
            "uuid": f"text-{turn}",
            "parentUuid": f"prompt-{turn}",
            "requestId": f"req-{turn}",
            "message": {
                **response,
                "content": [{"type": "text", "text": "synthetic reply"}],
                "usage": {"input_tokens": 3, "output_tokens": 1},
            },
        },
        {
            **common,
            "type": "assistant",
            "uuid": f"call-{turn}",
            "parentUuid": f"text-{turn}",
            "requestId": f"req-{turn}",
            "message": {
                **response,
                "content": [tool_use],
                "usage": {"input_tokens": 3, "output_tokens": 20},
            },
        },
        {
            **common,
            "type": "user",
            "uuid": f"result-{turn}",
            "parentUuid": f"call-{turn}",
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": f"toolu-{turn}",
                        "content": f"line {turn} of synthetic output\n" * _TOOL_RESULT_LINES,
                    }
                ],
            },
        },
    ]


class TranscriptReplay:
    """A synthetic session on disk, and the operations a runner's forwarder polls on it."""

    def __init__(self, directory: Path) -> None:
        self.bridge_dir = directory / "bridge"
        self.bridge_dir.mkdir()
        # A statusLine cost, without which the forwarder posts no usage.
        (self.bridge_dir / "context.json").write_text(
            json.dumps({"context_window_size": 200_000, "total_cost_usd": 0.01, "model": MODEL}),
            encoding="utf-8",
        )
        self.transcript = directory / f"{SESSION_ID}.jsonl"
        self.transcript.touch()
        self.turns = 0
        # A sub-agent whose spawn record never lands keeps spawn correlation running each poll.
        subagents = forwarder._subagents_dir_for_transcript(self.transcript)
        subagents.mkdir(parents=True)
        (subagents / "agent-orphan.meta.json").write_text(
            json.dumps({"agentType": "test", "description": "orphan", "toolUseId": "toolu-none"}),
            encoding="utf-8",
        )
        self._dedupe = forwarder._ForwardDedupeState()
        self._subagents = forwarder.SubagentForwardState(subagents={})
        self._cost_cache: dict[Path, forwarder._TranscriptUsageCacheEntry] = {}
        self._items_cursor = self._cursor_at(0)
        self.posted_usage: list[dict[str, Any]] = []
        self.posted_items = 0

    def append(self, byte_count: int) -> None:
        """Append whole turns until at least *byte_count* bytes were added."""
        written = 0
        with self.transcript.open("ab") as handle:
            while written < byte_count:
                for record in turn_records(self.turns):
                    line = json.dumps(record, ensure_ascii=False).encode("utf-8") + b"\n"
                    written += handle.write(line)
                self.turns += 1

    def _cursor_at(self, byte_offset: int) -> forwarder.TranscriptForwardState:
        return forwarder.TranscriptForwardState(
            transcript_path=self.transcript,
            line_cursor=0,
            byte_offset=byte_offset,
            current_response_id=None,
            seen_source_ids=(),
        )

    def start_items_at_end(self) -> None:
        """Take what is on disk as forwarded already, as in a session that has been working."""
        self._items_cursor = self._cursor_at(self.transcript.stat().st_size)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body["type"] == "external_conversation_item":
            self.posted_items += 1
        elif "cumulative_cost_usd" in body["data"]:
            self.posted_usage.append(body["data"])
        return httpx.Response(202, json={})

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.MockTransport(self._handle), base_url="https://fixture.invalid"
        )

    async def _forward_items(
        self, client: httpx.AsyncClient, state: forwarder.TranscriptForwardState
    ) -> forwarder.TranscriptForwardState:
        return await forwarder._forward_available_items(
            client=client,
            session_id="conversation-test",
            bridge_dir=self.bridge_dir,
            agent_name="claude-native-ui",
            state=state,
            retry_tracker=forwarder._PostRetryTracker(base_delay_s=0.0),
            dedupe=self._dedupe,
        )

    def forward_backlog(self) -> None:
        """Forward the whole transcript's items, as a forwarder without a saved cursor does."""

        async def run() -> None:
            async with self._client() as client:
                await self._forward_items(client, self._cursor_at(0))

        asyncio.run(run())

    async def _poll(self, client: httpx.AsyncClient) -> None:
        """Run the forwarder's item, spawn correlation and usage steps once, as its loop does."""
        self._items_cursor = await self._forward_items(client, self._items_cursor)
        retry = forwarder._PostRetryTracker(base_delay_s=0.0)
        self._subagents = await forwarder._forward_available_subagents(
            client=client,
            parent_session_id="conversation-test",
            bridge_dir=self.bridge_dir,
            transcript_path=self.transcript,
            state=self._subagents,
            agent_name="claude-native-ui",
            start_retry_tracker=retry,
            item_retry_tracker=retry,
            status_retry_tracker=retry,
        )
        await forwarder._forward_session_cost(
            client=client,
            session_id="conversation-test",
            bridge_dir=self.bridge_dir,
            parent_transcript_path=self.transcript,
            subagent_state=self._subagents,
            dedupe=self._dedupe,
            cost_cache=self._cost_cache,
        )

    def poll(self, polls: int, *, bytes_per_poll: int = 0, interval_s: float = 0.0) -> None:
        """Poll *polls* times, appending *bytes_per_poll* before each."""

        async def run() -> None:
            async with self._client() as client:
                for _ in range(polls):
                    self.append(bytes_per_poll)
                    await self._poll(client)
                    await asyncio.sleep(interval_s)

        asyncio.run(run())

    def check_fork_markers(self) -> bool:
        """Run both checks a ``SessionStart`` hook polls while it waits for a fork marker."""
        return bridge.transcript_has_forked_from_marker(
            self.transcript, claude_session_id=SESSION_ID, source_claude_session_id=None
        ) or bridge.transcript_has_recent_local_command(
            self.transcript,
            claude_session_id=SESSION_ID,
            recorded_at=0.0,
            command_names=frozenset({"/fork"}),
        )

    def append_compaction(self) -> None:
        """Append a compaction boundary that retains the last turn, and its summary."""
        kept = turn_records(self.turns - 1)
        boundary = {
            "type": "system",
            "subtype": "compact_boundary",
            "uuid": "boundary",
            "parentUuid": None,
            "compactMetadata": {
                "preservedMessages": {
                    "anchorUuid": "summary",
                    "uuids": [record["uuid"] for record in kept],
                }
            },
        }
        summary = {
            "type": "user",
            "uuid": "summary",
            "parentUuid": "boundary",
            "isCompactSummary": True,
            "message": {"role": "user", "content": "synthetic summary"},
        }
        with self.transcript.open("a", encoding="utf-8") as handle:
            for record in (boundary, summary):
                handle.write(json.dumps(record) + "\n")

    def persist_compaction(self) -> dict[str, Any]:
        """Persist the compaction as the ``SessionStart source=compact`` hook does."""
        projects = self.transcript.parent / "claude" / "projects" / "test"
        projects.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(FileExistsError):
            (projects / self.transcript.name).symlink_to(self.transcript)
        (self.bridge_dir / "state.json").write_text(
            json.dumps({"claude_session_id": SESSION_ID, "transcript_path": str(self.transcript)}),
            encoding="utf-8",
        )
        posted: list[dict[str, Any]] = []

        def handle(request: httpx.Request) -> httpx.Response:
            if request.method == "GET":
                return httpx.Response(200, json={"data": []})
            posted.append(json.loads(request.content))
            return httpx.Response(202, json={})

        async def run() -> None:
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(handle), base_url="https://fixture.invalid"
            ) as client:
                await forwarder._persist_native_compaction_item(
                    client, session_id="conversation-test", bridge_dir=self.bridge_dir
                )

        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.transcript.parent / "claude")}):
            asyncio.run(run())
        return posted[0]


def resident_bytes() -> int:
    """This process's resident memory."""
    statm = Path("/proc/self/statm")
    if statm.exists():
        import resource

        return int(statm.read_text().split()[1]) * resource.getpagesize()
    shown = subprocess.run(
        ["ps", "-o", "rss=", "-p", str(os.getpid())], capture_output=True, text=True, check=True
    )
    return int(shown.stdout) * 1024


@contextlib.contextmanager
def offline_pricing() -> Iterator[None]:
    """Price every model from a constant, so a replay never asks the online catalog."""
    from omnigent.llms.context_window import ModelPricing

    pricing = ModelPricing(input_per_token=1e-6, output_per_token=1e-6)
    with (
        patch("omnigent.llms.context_window.fetch_model_pricing", lambda _model: pricing),
        patch("omnigent.onboarding.provider_config.load_config", dict),
        patch.object(bridge, "_TRANSCRIPT_PRICING_CACHE", {}),
    ):
        yield


def _peak_bytes() -> int:
    for line in Path("/proc/self/status").read_text().splitlines():
        if line.startswith("VmHWM:"):
            return int(line.split()[1]) * 1024
    raise RuntimeError("no VmHWM in /proc/self/status")


BYTES_PER_POLL = 32 * 1024


def _operations(replay: TranscriptReplay) -> dict[str, Callable[[], object]]:
    path = replay.transcript

    def grow_then(read: Callable[..., object]) -> object:
        replay.append(BYTES_PER_POLL)
        return read(path, include_sidechains=False)

    return {
        "poll": lambda: replay.poll(1, bytes_per_poll=BYTES_PER_POLL),
        "usage": lambda: grow_then(bridge.compute_transcript_cumulative_usage),
        "spawn-ids": lambda: grow_then(forwarder._tool_use_ids_in_transcript),
        "fork-markers": replay.check_fork_markers,
        "compaction": replay.persist_compaction,
        "backlog": replay.forward_backlog,
    }


OPERATIONS = ("poll", "usage", "spawn-ids", "fork-markers", "compaction", "backlog")


def prepare(
    directory: Path, operation: str, byte_count: int
) -> tuple[TranscriptReplay, Callable[[], object]]:
    """
    Return a long replay and *operation* on it, ready to measure.

    The operation has run once on a tiny transcript, so what it imports is not counted.
    """
    made: list[tuple[TranscriptReplay, Callable[[], object]]] = []
    for name, size in (("warm", 1), ("long", byte_count)):
        (directory / name).mkdir()
        replay = TranscriptReplay(directory / name)
        replay.append(size)
        if operation == "compaction":
            replay.append_compaction()
        replay.start_items_at_end()
        made.append((replay, _operations(replay)[operation]))
    made[0][1]()
    return made[1]


def measure(
    operation: str, *, megabytes: int, polls: int, idle_polls: int, idle_interval_s: float
) -> dict[str, float]:
    """Resident memory before, at the peak of (Linux) and after replaying *operation*."""
    with tempfile.TemporaryDirectory() as directory, offline_pricing():
        replay, operate = prepare(Path(directory), operation, megabytes * _MIB)
        before = resident_bytes()
        peak_reset = Path("/proc/self/clear_refs")
        if peak_reset.exists():
            peak_reset.write_text("5")
        started = time.process_time()
        for _ in range(polls):
            operate()
        cpu_s = time.process_time() - started
        peak = _peak_bytes() if peak_reset.exists() else 0
        after_replay = resident_bytes()
        idle_started = time.monotonic()
        replay.poll(idle_polls, interval_s=idle_interval_s)
        idle_s = time.monotonic() - idle_started
        after_idle = resident_bytes()
    return {
        "before_mib": round(before / _MIB, 1),
        "peak_mib": round(peak / _MIB, 1),
        "after_replay_mib": round(after_replay / _MIB, 1),
        "after_idle_mib": round(after_idle / _MIB, 1),
        "cpu_s_per_poll": round(cpu_s / polls, 4),
        "idle_s": round(idle_s, 1),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--operation", choices=OPERATIONS, default="poll")
    parser.add_argument("--megabytes", type=int, default=40)
    parser.add_argument("--polls", type=int, default=20)
    parser.add_argument("--idle-polls", type=int, default=0)
    parser.add_argument("--idle-interval-s", type=float, default=0.0)
    options = parser.parse_args()
    json.dump(
        measure(
            options.operation,
            megabytes=options.megabytes,
            polls=options.polls,
            idle_polls=options.idle_polls,
            idle_interval_s=options.idle_interval_s,
        ),
        sys.stdout,
    )
