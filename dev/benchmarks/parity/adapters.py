"""Live transports: both arms are a CLI's own TUI in tmux, timed from its own record.

* spawn: launch (or session create) until the composer takes input.
* inject: submit until the CLI records the user turn.
* tool: the CLI's record of the tool call until its result, so hooks are inside.
* mcp: ``tools/call`` through the server's MCP proxy, less a ``/health`` round trip.

The standalone arm pastes into the pane; the native arm posts to the Omnigent
server, which is the path the canary measures. Claude's record is its JSONL
transcript, agy's its trajectory steps over connect-RPC. Both must run on the
host that runs this script.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import statistics
import subprocess
import tempfile
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx

from dev.benchmarks.parity.canary import (
    AUTH_EXPIRED,
    FAILED,
    HARNESSES,
    NATIVE,
    TrialResult,
)
from omnigent.host.daemon_launch import launch_or_reuse_daemon_runner, wait_for_runner_online
from omnigent.native.native_terminal import bind_session_runner
from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN

# Fixed workload: one tool turn, then one warm turn without tools.
TOOL_PROMPT = "Run the shell command `echo parity` with your shell tool, then reply: done"
WARM_PROMPT = "Reply with the single word: ok"

_READY_TIMEOUT_S = 90.0
_TURN_TIMEOUT_S = 180.0
_POLL_S = 0.02
# Turn timings come from the record's own stamps, so reading it can poll slowly.
_RECORD_POLL_S = 0.2
_MCP_CALLS = 5
_MCP_TOOL = "sys_session_get_info"

_AUTH_MARKERS = re.compile(
    r"please run /login|oauth token (has )?(expired|revoked)|invalid api key|"
    r"authentication_error|not (logged|signed) in|sign in with google|invalid_grant",
    re.IGNORECASE,
)


class TrialError(Exception):
    """A trial that produced no timings; ``reason`` is a fixed code."""

    def __init__(self, reason: str, *, status: str = FAILED) -> None:
        super().__init__(reason)
        self.reason = reason
        self.status = status


def looks_auth_expired(text: str) -> bool:
    """Whether a pane or error record says the CLI's login no longer works."""
    return _AUTH_MARKERS.search(text) is not None


@dataclass
class Turn:
    """Timestamps (epoch seconds) of one turn, read from the CLI's own record."""

    accepted_at: float | None = None
    tool_started_at: float | None = None
    tool_ended_at: float | None = None
    ended_at: float | None = None
    auth_expired: bool = False


def _epoch(value: object) -> float | None:
    if not isinstance(value, str):
        return None
    # agy stamps nanoseconds, which fromisoformat rejects.
    trimmed = re.sub(r"(\.\d{6})\d+", r"\1", value).replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(trimmed).timestamp()
    except ValueError:
        return None


def claude_turn(entries: Sequence[dict[str, Any]], prompt: str) -> Turn:
    """Read the latest turn that submitted *prompt* from Claude transcript entries."""
    turn = Turn()
    tool_id = None
    for entry in entries:
        message = entry.get("message")
        if not isinstance(message, dict):
            continue
        at = _epoch(entry.get("timestamp"))
        content = message.get("content")
        blocks = content if isinstance(content, list) else [{"type": "text", "text": content}]
        blocks = [block for block in blocks if isinstance(block, dict)]
        if entry.get("type") == "user" and any(
            block.get("type") == "text" and prompt in str(block.get("text")) for block in blocks
        ):
            turn, tool_id = Turn(accepted_at=at), None
            continue
        if turn.accepted_at is None:
            continue
        if entry.get("isApiErrorMessage") and looks_auth_expired(json.dumps(content)):
            turn.auth_expired = True
        for block in blocks:
            if block.get("type") == "tool_use" and tool_id is None:
                tool_id, turn.tool_started_at = block.get("id"), at
            elif block.get("type") == "tool_result" and block.get("tool_use_id") == tool_id:
                turn.tool_ended_at = at
        if message.get("stop_reason") == "end_turn":
            turn.ended_at = at
    return turn


def agy_turn(steps: Sequence[dict[str, Any]], prompt: str) -> Turn:
    """Read the latest turn that submitted *prompt* from agy trajectory steps."""
    turn = Turn()
    for step in steps:
        kind = str(step.get("type", "")).removeprefix("CORTEX_STEP_TYPE_")
        metadata = step.get("metadata")
        metadata = metadata if isinstance(metadata, dict) else {}
        created = _epoch(metadata.get("createdAt"))
        completed = _epoch(metadata.get("completedAt"))
        if kind == "USER_INPUT":
            if prompt in json.dumps(step.get("userInput", {}), ensure_ascii=False):
                turn = Turn(accepted_at=created)
            continue
        if turn.accepted_at is None:
            continue
        if kind == "ERROR_MESSAGE" and looks_auth_expired(json.dumps(step)):
            turn.auth_expired = True
        done = step.get("status") == "CORTEX_STEP_STATUS_DONE"
        if kind == "RUN_COMMAND" and done and turn.tool_started_at is None:
            turn.tool_started_at, turn.tool_ended_at = created, completed
        planner = step.get("plannerResponse")
        if kind == "PLANNER_RESPONSE" and done and isinstance(planner, dict):
            # A planner step with no tool call is the turn's reply.
            if not planner.get("toolCalls") and (planner.get("response") or "").strip():
                turn.ended_at = completed
    return turn


def _tmux(socket: str, *args: str, stdin: str | None = None) -> str:
    done = subprocess.run(
        ["tmux", "-S", socket, *args],
        input=stdin,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    if done.returncode != 0:
        raise TrialError("tmux_error")
    return done.stdout


def _pane(socket: str, target: str) -> str:
    return _tmux(socket, "capture-pane", "-p", "-t", target)


def _pane_ready(harness: str, pane: str) -> bool:
    if harness == "claude":
        from omnigent.harnesses.claude_native.bridge import claude_pane_text_ready

        return claude_pane_text_ready(pane)
    from omnigent.harnesses.antigravity_native import bridge

    return bridge._AGY_IDLE_MARKER in pane


def _wait(
    probe: Callable[[], Any],
    timeout_s: float,
    reason: str,
    socket: str,
    target: str,
    *,
    poll_s: float = _POLL_S,
) -> Any:
    """Poll *probe* until truthy, turning a login notice in the pane into auth-expired."""
    deadline = time.monotonic() + timeout_s
    checked = 0.0
    while time.monotonic() < deadline:
        found = probe()
        if found:
            return found
        if time.monotonic() - checked > 2.0:
            checked = time.monotonic()
            if looks_auth_expired(_pane(socket, target)):
                raise TrialError("login_required", status=AUTH_EXPIRED)
        time.sleep(poll_s)
    raise TrialError(reason)


@dataclass
class _Session:
    """A live TUI: its pane, how to submit to it, and where its record is."""

    socket: str
    target: str
    submit: Callable[[str], None]
    record: Callable[[str], Turn]


def measure_turns(session: _Session) -> TrialResult:
    """Run the two-turn workload and return its timings; spawn and MCP are the caller's."""
    inject: dict[str, float] = {}
    tool_ms = total = 0.0
    for kind, prompt in (("first", TOOL_PROMPT), ("warm", WARM_PROMPT)):
        submitted = time.time()
        session.submit(prompt)

        def ended(prompt: str = prompt, submitted: float = submitted) -> Turn | None:
            turn = session.record(prompt)
            # An earlier session's record can hold the same prompt.
            if turn.accepted_at is None or turn.accepted_at < submitted - 1.0:
                return None
            if turn.auth_expired:
                raise TrialError("api_rejected_login", status=AUTH_EXPIRED)
            return turn if turn.ended_at is not None else None

        turn = _wait(
            ended,
            _TURN_TIMEOUT_S,
            "turn_timeout",
            session.socket,
            session.target,
            poll_s=_RECORD_POLL_S,
        )
        assert turn.accepted_at is not None and turn.ended_at is not None  # ended() checked
        inject[kind] = (turn.accepted_at - submitted) * 1000
        total += (turn.ended_at - submitted) * 1000
        if kind == "first":
            if turn.tool_started_at is None or turn.tool_ended_at is None:
                raise TrialError("no_tool_call")
            tool_ms = (turn.tool_ended_at - turn.tool_started_at) * 1000
    return TrialResult(
        inject_first_ms=inject["first"],
        inject_warm_ms=inject["warm"],
        tool_ms=tool_ms,
        turn_total_ms=total,
    )


def _claude_record(session_id: Callable[[], str | None]) -> Callable[[str], Turn]:
    config = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")

    def read(prompt: str) -> Turn:
        native_id = session_id()
        paths = list(config.glob(f"projects/*/{native_id}.jsonl")) if native_id else []
        entries = []
        for path in paths:
            for line in path.read_text(encoding="utf-8").splitlines():
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue  # a line still being written
                if isinstance(entry, dict):
                    entries.append(entry)
        return claude_turn(entries, prompt)

    return read


def _agy_record(socket: str, target: str) -> Callable[[str], Turn]:
    from omnigent.harnesses.antigravity_native import rpc

    def read(prompt: str) -> Turn:
        port = rpc.resolve_pane_agy_rpc_port(Path(socket), target)
        if port is None:
            return Turn()
        try:
            summaries = rpc.get_all_cascade_trajectories(port).get("trajectorySummaries")
            turn = Turn()
            for cascade in summaries if isinstance(summaries, dict) else {}:
                found = agy_turn(rpc.get_trajectory_steps(port, cascade), prompt)
                if (found.accepted_at or 0) > (turn.accepted_at or 0):
                    turn = found
            return turn
        except (httpx.HTTPError, ValueError):
            return Turn()

    return read


class LiveRunner:
    """
    Runs trials against the installed CLIs and a running Omnigent server.

    :param workspace: A directory both CLIs already trust, on this host.
    :param server: Omnigent server base URL.
    :param host_id: The server's id for this host.
    :param models: Pinned model per harness.
    :param headers: Auth headers for the server, if it needs any.
    """

    def __init__(
        self,
        *,
        workspace: Path,
        server: str,
        host_id: str,
        models: dict[str, str],
        headers: dict[str, str] | None = None,
    ) -> None:
        self._workspace = workspace
        self._host_id = host_id
        self._models = models
        headers = {"Origin": OMNIGENT_INTERNAL_WS_ORIGIN, **(headers or {})}
        self._client = httpx.Client(base_url=server, timeout=180.0, headers=headers)

    def run_trial(self, harness: str, arm: str) -> TrialResult:
        """Run one fresh session and tear it down."""
        try:
            if arm == NATIVE:
                return self._native(harness)
            return self._standalone(harness)
        except TrialError as error:
            return TrialResult(status=error.status, reason=error.reason)
        except httpx.HTTPStatusError as error:
            code = error.response.status_code
            status = AUTH_EXPIRED if code in (401, 403) else FAILED
            return TrialResult(status=status, reason=f"http_{code}")

    def _standalone(self, harness: str) -> TrialResult:
        native_id = str(uuid.uuid4())
        argv = [harness, "--model", self._models[harness], "--dangerously-skip-permissions"]
        if harness == "claude":
            argv += ["--session-id", native_id]
        scratch = tempfile.mkdtemp(prefix="parity-")
        socket, target = str(Path(scratch) / "tmux.sock"), "main"
        try:
            started = time.monotonic()
            _tmux(
                socket, "new-session", "-d", "-s", target, "-x", "200", "-y", "50",
                "-c", str(self._workspace), *argv,
            )  # fmt: skip
            _wait(
                lambda: _pane_ready(harness, _pane(socket, target)),
                _READY_TIMEOUT_S, "not_ready", socket, target,
            )  # fmt: skip
            spawn_ms = (time.monotonic() - started) * 1000

            def submit(prompt: str) -> None:
                _tmux(socket, "load-buffer", "-b", "parity", "-", stdin=prompt)
                _tmux(socket, "paste-buffer", "-p", "-d", "-b", "parity", "-t", target)
                _tmux(socket, "send-keys", "-t", target, "Enter")

            record = (
                _claude_record(lambda: native_id)
                if harness == "claude"
                else _agy_record(socket, target)
            )
            turns = measure_turns(_Session(socket, target, submit, record))
            return replace(turns, spawn_ms=spawn_ms)
        finally:
            subprocess.run(["tmux", "-S", socket, "kill-server"], capture_output=True, check=False)
            shutil.rmtree(scratch, ignore_errors=True)

    def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        response = self._client.request(method, path, **kwargs)
        response.raise_for_status()
        return response.json()

    def _native(self, harness: str) -> TrialResult:
        agents = self._request("GET", "/v1/agents")["data"]
        name = f"{HARNESSES[harness]}-ui"
        agent_id = next((a["id"] for a in agents if a.get("name") == name), None)
        if agent_id is None:
            raise TrialError("agent_not_registered")
        started = time.monotonic()
        session_id = self._request(
            "POST",
            "/v1/sessions",
            json={
                "agent_id": agent_id,
                "host_id": self._host_id,
                "workspace": str(self._workspace),
                "model_override": self._models[harness],
                "terminal_launch_args": ["--dangerously-skip-permissions"],
            },
        )["id"]
        try:
            self._bind_runner(session_id)
            terminal = self._request(
                "POST",
                f"/v1/sessions/{session_id}/resources/terminals",
                json={"terminal": harness, "session_key": "main", "ensure_native_terminal": True},
            )["metadata"]
            socket, target = terminal["tmux_socket"], terminal["tmux_target"]
            _wait(
                lambda: _pane_ready(harness, _pane(socket, target)),
                _READY_TIMEOUT_S, "not_ready", socket, target,
            )  # fmt: skip
            spawn_ms = (time.monotonic() - started) * 1000

            def submit(prompt: str) -> None:
                content = [{"type": "input_text", "text": prompt}]
                self._request(
                    "POST",
                    f"/v1/sessions/{session_id}/events",
                    json={"type": "message", "data": {"role": "user", "content": content}},
                )

            def native_id() -> str | None:
                return self._request("GET", f"/v1/sessions/{session_id}").get(
                    "external_session_id"
                )

            record = (
                _claude_record(native_id) if harness == "claude" else _agy_record(socket, target)
            )
            turns = measure_turns(_Session(socket, target, submit, record))
            return replace(turns, spawn_ms=spawn_ms, mcp_call_ms=self._mcp_calls(session_id))
        finally:
            self._client.delete(f"/v1/sessions/{session_id}")

    def _bind_runner(self, session_id: str) -> None:
        """Launch a runner on this host for the session; terminal ensure needs one."""

        async def run() -> None:
            async with httpx.AsyncClient(
                base_url=self._client.base_url, timeout=180.0, headers=self._client.headers
            ) as client:
                runner_id = await launch_or_reuse_daemon_runner(
                    client,
                    host_id=self._host_id,
                    session_id=session_id,
                    workspace=str(self._workspace),
                )
                await wait_for_runner_online(client, runner_id, timeout_s=_READY_TIMEOUT_S)
                await bind_session_runner(client, session_id, runner_id)

        asyncio.run(run())

    def _mcp_calls(self, session_id: str) -> tuple[float, ...]:
        """Time ``tools/call`` on the server, less the median ``/health`` round trip."""

        def timed(call: Callable[[], Any]) -> tuple[float, Any]:
            started = time.monotonic()
            body = call()
            return (time.monotonic() - started) * 1000, body

        rtt = statistics.median(
            timed(lambda: self._request("GET", "/health"))[0] for _ in range(_MCP_CALLS)
        )
        samples = []
        for number in range(_MCP_CALLS):
            payload = {
                "jsonrpc": "2.0",
                "id": number,
                "method": "tools/call",
                "params": {"name": _MCP_TOOL, "arguments": {}},
            }
            elapsed, body = timed(
                lambda payload=payload: self._request(
                    "POST", f"/v1/sessions/{session_id}/mcp", json=payload
                )
            )
            if "error" in body or body.get("result", {}).get("isError"):
                raise TrialError("mcp_error")
            samples.append(max(0.0, elapsed - rtt))
        return tuple(samples)
