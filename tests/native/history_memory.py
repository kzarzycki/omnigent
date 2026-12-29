"""Drive one long-history path in this process and print how far its peak memory rose."""

from __future__ import annotations

import asyncio
import contextlib
import http.server
import json
import multiprocessing
import os
import resource
import struct
import sys
import tempfile
from collections.abc import Callable, Iterator
from multiprocessing.connection import Connection
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qsl, urlsplit

import httpx

_LINE = "a line of output → ok\n"
_STEP_BYTES = 9_000


def _peak_mb() -> float:
    status = Path("/proc/self/status")
    if not status.exists():
        # macOS, which counts in bytes.
        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024 / 1024
    # Not getrusage: on Linux its peak can come from the process that started this one.
    line = next(line for line in status.read_text().splitlines() if line.startswith("VmHWM:"))
    return int(line.split()[1]) / 1024


def _steps(count: int) -> Iterator[dict[str, Any]]:
    for index in range(count):
        step: dict[str, Any] = {
            "status": "CORTEX_STEP_STATUS_DONE",
            "metadata": {
                "createdAt": "2026-01-01T00:00:00Z",
                "sourceTrajectoryStepInfo": {"trajectoryId": "trajectory", "stepIndex": index},
            },
        }
        if index % 10 == 0:
            step |= {
                "type": "CORTEX_STEP_TYPE_USER_INPUT",
                "userInput": {"userResponse": f"question {index}"},
            }
        else:
            text = f"{index} " + _LINE * (_STEP_BYTES // len(_LINE.encode()))
            step |= {
                "type": "CORTEX_STEP_TYPE_PLANNER_RESPONSE",
                "plannerResponse": {"modifiedResponse": text},
            }
        yield step


def _serve_agy(step_count: int, connection: Connection) -> None:
    """Answer as agy does, from a process of its own so its copy is not measured."""
    steps = ",".join(json.dumps(step, ensure_ascii=False) for step in _steps(step_count))
    snapshot = f'{{"steps":[{steps}]}}'.encode()
    update = (
        f'{{"update":{{"mainTrajectoryUpdate":{{"stepsUpdate":'
        f'{{"indices":{json.dumps(list(range(step_count)))},"steps":[{steps}]}}}}}}}}'
    ).encode()
    trailer = struct.pack(">BI", 2, 0)
    stream = struct.pack(">BI", 0, len(update)) + update + trailer

    class _Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None:
            return

        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["Content-Length"]))
            body = stream if self.path.endswith("StreamAgentStateUpdates") else snapshot
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    connection.send(server.server_port)
    server.serve_forever()


@contextlib.contextmanager
def _served(serve: Callable[[int, Connection], None], count: int) -> Iterator[int]:
    """Run *serve* in another process and give the port it answers on."""
    context = multiprocessing.get_context("spawn")
    ours, theirs = context.Pipe()
    server = context.Process(target=serve, args=(count, theirs), daemon=True)
    server.start()
    try:
        yield ours.recv()
    finally:
        server.kill()


async def _mirror_agy(loop_name: str, history_mb: int) -> dict[str, float]:
    from omnigent.harnesses.antigravity_native import reader, rpc

    step_count = history_mb * 1024 * 1024 // _STEP_BYTES
    posted: list[str] = []

    async def post(*, payload: dict[str, Any], **_options: object) -> object:
        if payload["type"] == "external_conversation_item":
            posted.append(payload["data"]["source_id"])
        return httpx.Response(200, json={}, request=httpx.Request("POST", "http://server"))

    async def no_interaction(*_args: object) -> None:
        raise AssertionError("no step waits")

    async def no_sleep(_seconds: float) -> None:
        return

    rounds = iter([False, False, False])
    state = reader._ReaderState(seen=set(), interacted=set())
    with _served(_serve_agy, step_count) as port:
        before = _peak_mb()
        with (
            patch.object(rpc, "_port_scheme", lambda _port: "http"),
            patch.object(rpc, "_csrf_token_for_port", lambda _port: None),
            patch.object(reader, "post_session_event_with_retry", post),
            patch.object(reader, "_sleep", no_sleep),
        ):
            options: dict[str, Any] = {
                "port": port,
                "cascade_id": "cascade",
                "client": None,
                "session_id": "session",
                "on_pending_interaction": no_interaction,
                "state": state,
                # The first read mirrors everything, the next two nothing.
                "stop": lambda: next(rounds, True),
            }
            if loop_name == "poll":
                await reader._poll_loop(poll_interval_s=0, **options)
            else:
                await reader._stream_loop(**options)
    assert len(state.seen) == step_count
    assert len(posted) == len(set(posted)) == step_count
    return {"growth_mb": _peak_mb() - before}


def _serve_items(item_count: int, connection: Connection) -> None:
    """Answer the session items API, from a process of its own as agy's steps are."""
    text = _LINE * (_STEP_BYTES // len(_LINE.encode()))

    class _Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None:
            return

        def do_GET(self) -> None:
            url = urlsplit(self.path)
            body: dict[str, Any] = {}
            if url.path.endswith("/items"):
                params = dict(parse_qsl(url.query))
                start = int(params.get("after", -1)) + 1
                end = min(item_count, start + int(params["limit"]))
                body = {
                    "data": [_item(index, text) for index in range(start, end)],
                    "has_more": end < item_count,
                    "last_id": str(end - 1),
                }
            raw = json.dumps(body, ensure_ascii=False).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    connection.send(server.server_port)
    server.serve_forever()


def _item(index: int, text: str) -> dict[str, Any]:
    from_assistant = index % 2 == 1
    return {
        "id": str(index),
        "type": "message",
        "role": "assistant" if from_assistant else "user",
        "response_id": f"response {index}",
        "content": [
            {
                "type": "output_text" if from_assistant else "input_text",
                "text": f"{index} {text}",
            }
        ],
    }


async def _resume_claude(history_mb: int) -> dict[str, float]:
    from omnigent.harnesses.claude_native import main

    item_count = history_mb * 1024 * 1024 // _STEP_BYTES
    directory = Path(tempfile.mkdtemp())
    os.environ["CLAUDE_CONFIG_DIR"] = str(directory / "claude")
    with _served(_serve_items, item_count) as port:
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=60
        ) as client:
            before = _peak_mb()
            transcript = await main._ensure_local_claude_resume_transcript(
                client,
                session_id="conv_history",
                external_session_id="02857840-6362-408f-b41f-309e396ed7c6",
                workspace=directory,
                bridge_dir=directory / "bridge",
            )
            growth = _peak_mb() - before
    assert transcript is not None
    with transcript.open() as lines:
        assert sum(1 for _ in lines) == item_count
    return {"growth_mb": growth}


def _scan_claude_spawns(history_mb: int) -> dict[str, float]:
    from omnigent.harnesses.claude_native import forwarder

    path = Path(tempfile.mkdtemp()) / "transcript.jsonl"
    text = _LINE * (_STEP_BYTES // len(_LINE.encode()))
    with path.open("w") as transcript:
        for index in range(history_mb * 1024 * 1024 // _STEP_BYTES):
            blocks: list[dict[str, Any]] = [{"type": "text", "text": text}]
            if index % 1000 == 0:
                blocks.append({"type": "tool_use", "name": "Agent", "id": f"spawn-{index}"})
            record = {"type": "assistant", "message": {"content": blocks}}
            transcript.write(json.dumps(record, ensure_ascii=False) + "\n")
    before = _peak_mb()
    found = forwarder._spawn_tool_use_ids_cached(path, include_sidechains=False)
    growth = _peak_mb() - before
    assert "spawn-0" in found and len(found) == index // 1000 + 1
    return {"growth_mb": growth}


def measure(path_name: str, history_mb: int) -> dict[str, float]:
    """Return how much the peak rose while *path_name* handled *history_mb* of history."""
    if path_name in ("agy-poll", "agy-stream"):
        return asyncio.run(_mirror_agy(path_name.removeprefix("agy-"), history_mb))
    if path_name == "claude-resume":
        return asyncio.run(_resume_claude(history_mb))
    return _scan_claude_spawns(history_mb)


if __name__ == "__main__":
    print(json.dumps(measure(sys.argv[1], int(sys.argv[2]))))
