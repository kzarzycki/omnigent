"""One ACP agent process serving several conversations.

ACP lets one agent hold many sessions, so executors in the same harness worker can share the
process. Each executor gets an :class:`AgentProcessHandle`, shaped like the
``asyncio.subprocess.Process`` it would otherwise own, and speaks JSON-RPC to it as usual.
The router keeps the conversations apart:

* a client request's id is rewritten to one unique in the process, and restored on its response;
* what the agent sends about a session goes to the handle that opened that session;
* ``initialize`` reaches the agent once, and every later handle gets the same answer;
* closing a handle ends only its own sessions; closing the last one ends the process.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import json
import logging
import signal
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol, TypeAlias

from omnigent.inner import _proc

logger = logging.getLogger(__name__)

_JsonObject: TypeAlias = dict[str, Any]  # type: ignore[explicit-any]

# One line may carry a whole tool output, far over asyncio's 64 KiB default.
STREAM_LIMIT = 16 * 1024 * 1024

# An agent whose work outlives its client names the notification that says the client let a
# session go: ``{"omnigentSessionDetached": {"method": ...}}``. Others get ``session/cancel``.
_SESSION_DETACHED_CAPABILITY = "omnigentSessionDetached"

_INITIALIZE = "initialize"
_SESSION_NEW = "session/new"
_SESSION_PROMPT = "session/prompt"
_REQUEST_PERMISSION = "session/request_permission"


class OpenAgentProcess(Protocol):
    """Give an executor a handle on the agent process for this command and environment."""

    async def __call__(
        self, command: Sequence[str], env: Mapping[str, str], *, cancel_on_close: bool
    ) -> AgentProcessHandle: ...


@dataclass(frozen=True)
class _ClientRequest:
    """A request sent to the agent, and whose it is."""

    handle: AgentProcessHandle
    request_id: object
    method: str


class _HandleInput:
    """The write side of a handle, in the shape of ``Process.stdin``."""

    def __init__(self, handle: AgentProcessHandle) -> None:
        self._handle = handle

    def write(self, data: bytes) -> None:
        agent = self._handle.agent
        if self._handle.closed or agent.ended:
            raise ConnectionResetError("the shared ACP agent process has ended")
        for line in data.split(b"\n"):
            if line.strip():
                agent.from_client(self._handle, json.loads(line))

    async def drain(self) -> None:
        stdin = self._handle.agent.process.stdin
        assert stdin is not None
        await stdin.drain()

    def close(self) -> None:
        """Leave the agent's stdin open: other handles write to it until the last one goes."""


class AgentProcessHandle:
    """One conversation's view of the shared process.

    ``pid`` is ``None`` so that :mod:`omnigent.inner._proc` calls :meth:`terminate` and
    :meth:`kill` here instead of signalling a process tree other conversations use.
    """

    pid: int | None = None

    def __init__(self, agent: _SharedAgent, *, cancel_on_close: bool) -> None:
        self.agent = agent
        self.cancel_on_close = cancel_on_close
        self.sessions: set[str] = set()
        self.stdin = _HandleInput(self)
        self.stdout = asyncio.StreamReader(limit=STREAM_LIMIT)
        self.stderr = asyncio.StreamReader(limit=STREAM_LIMIT)
        self._closed_with: int | None = None
        self._closed = asyncio.Event()

    @property
    def closed(self) -> bool:
        """Whether this conversation let the process go while others still use it."""
        return self._closed_with is not None

    @property
    def returncode(self) -> int | None:
        return self._closed_with if self.closed else self.agent.process.returncode

    async def wait(self) -> int:
        waiters = [
            asyncio.ensure_future(self._closed.wait()),
            asyncio.ensure_future(self.agent.process.wait()),
        ]
        try:
            await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for waiter in waiters:
                waiter.cancel()
        code = self.returncode
        assert code is not None
        return code

    def terminate(self) -> None:
        self._stop(force=False)

    def kill(self) -> None:
        self._stop(force=True)

    def _stop(self, *, force: bool) -> None:
        if self.returncode is not None:
            return
        if self.agent.handles == {self}:
            self.agent.stop(force=force)
            return
        self._closed_with = -int(getattr(signal, "SIGKILL", 9) if force else signal.SIGTERM)
        self.agent.release(self)
        self.stdout.feed_eof()
        self.stderr.feed_eof()
        self._closed.set()


class _SharedAgent:
    """A live agent process and the routes between it and its handles."""

    def __init__(self, process: asyncio.subprocess.Process, name: str) -> None:
        self.process = process
        self.name = name
        self.handles: set[AgentProcessHandle] = set()
        self.ended = False  # stdout reached EOF: nothing sent now is answered
        self._retired = False  # stopping, or not answering: no new handle may join
        self._last_request_id = 0
        self._client_requests: dict[object, _ClientRequest] = {}
        # The agent's own requests that a handle has not answered yet, by JSON-encoded id.
        self._agent_requests: dict[str, tuple[AgentProcessHandle, _JsonObject]] = {}
        self._routes: dict[str, AgentProcessHandle] = {}
        self._released_sessions: set[str] = set()
        # Messages about a session whose ``session/new`` answer has not come yet.
        self._unclaimed: dict[str, list[_JsonObject]] = {}
        self._initialize_answer: _JsonObject | None = None
        self._initialize_waiters: list[tuple[AgentProcessHandle, object]] = []
        # An empty context: the reader outlives the conversation that started the process, so
        # it must not log under that conversation's id.
        self._readers = [
            asyncio.create_task(reader, context=contextvars.Context())
            for reader in (self._read_stdout(), self._read_stderr())
        ]

    @property
    def joinable(self) -> bool:
        return not (self._retired or self.ended or self.process.returncode is not None)

    def stop(self, *, force: bool) -> None:
        """End the process for its last handle, which then sees the real exit."""
        self._retired = True
        if force:
            _proc.kill_tree(self.process)
            return
        with contextlib.suppress(Exception):
            assert self.process.stdin is not None
            self.process.stdin.close()
        _proc.terminate_tree(self.process)

    def release(self, handle: AgentProcessHandle) -> None:
        """Forget *handle* and let the agent drop its sessions; the process stays."""
        self.handles.discard(handle)
        if any(waiting is handle for waiting, _ in self._initialize_waiters):
            self._retired = True  # it gave up on the handshake, so nobody else should join
        self._initialize_waiters = [w for w in self._initialize_waiters if w[0] is not handle]
        for session_id in handle.sessions:
            self._routes.pop(session_id, None)
            self._let_session_go(handle, session_id)
        for key, (owner, request) in list(self._agent_requests.items()):
            if owner is handle:
                del self._agent_requests[key]
                self._refuse(request)

    # ---- client to agent ----

    def from_client(self, handle: AgentProcessHandle, message: _JsonObject) -> None:
        method, request_id = message.get("method"), message.get("id")
        if method is None:  # an answer to the agent's own request: its id is the agent's
            self._agent_requests.pop(json.dumps(request_id), None)
            self._write(message)
            return
        params = message.get("params")
        session_id = params.get("sessionId") if isinstance(params, dict) else None
        if isinstance(session_id, str):
            self._claim(handle, session_id)
        if request_id is None:
            self._write(message)
            return
        if method == _INITIALIZE:
            if self._initialize_answer is not None:
                self._deliver(handle, {**self._initialize_answer, "id": request_id})
                return
            self._initialize_waiters.append((handle, request_id))
            if len(self._initialize_waiters) > 1:
                return
        self._last_request_id += 1
        self._client_requests[self._last_request_id] = _ClientRequest(handle, request_id, method)
        self._write({**message, "id": self._last_request_id})

    def _claim(self, handle: AgentProcessHandle, session_id: str) -> None:
        if self._routes.setdefault(session_id, handle) is handle:
            handle.sessions.add(session_id)
            self._released_sessions.discard(session_id)

    def _write(self, message: _JsonObject) -> None:
        assert self.process.stdin is not None
        self.process.stdin.write((json.dumps(message) + "\n").encode())

    # ---- agent to client ----

    async def _read_stdout(self) -> None:
        assert self.process.stdout is not None
        try:
            while True:
                try:
                    line = await self.process.stdout.readline()
                except ValueError:  # over STREAM_LIMIT: only the message's owner misses it
                    logger.error("acp[%s]: dropped an oversized stdout line", self.name)
                    continue
                if not line:
                    return
                try:
                    message = json.loads(line)
                except ValueError:
                    if line.strip():
                        logger.debug("acp[%s]: non-JSON stdout line: %r", self.name, line[:200])
                    continue
                if isinstance(message, dict):
                    try:
                        self._from_agent(message)
                    except Exception:
                        logger.exception("acp[%s]: could not route a message", self.name)
        finally:
            self.ended = True
            for handle in self.handles:
                handle.stdout.feed_eof()

    async def _read_stderr(self) -> None:
        """Give stderr to the handles still starting, whose failure it may explain."""
        assert self.process.stderr is not None
        while True:
            try:
                line = await self.process.stderr.readline()
            except ValueError:
                continue
            if not line:
                break
            starting = [handle for handle in self.handles if not handle.sessions]
            for handle in starting:
                handle.stderr.feed_data(line)
            if not starting:
                text = line.decode(errors="replace").rstrip()[:500]
                logger.debug("acp[%s] stderr: %s", self.name, text)
        for handle in self.handles:
            handle.stderr.feed_eof()

    def _from_agent(self, message: _JsonObject) -> None:
        if "method" in message:
            self._route(message)
            return
        request = self._client_requests.pop(message.get("id"), None)
        if request is None:
            logger.debug("acp[%s]: answer to no known request", self.name)
        elif request.method == _INITIALIZE:
            if "error" not in message:
                self._initialize_answer = message
            waiters, self._initialize_waiters = self._initialize_waiters, []
            for handle, request_id in waiters:
                self._deliver(handle, {**message, "id": request_id})
        else:
            if request.method == _SESSION_NEW:
                self._session_opened(request.handle, message)
            self._deliver(request.handle, {**message, "id": request.request_id})

    def _session_opened(self, handle: AgentProcessHandle, message: _JsonObject) -> None:
        result = message.get("result")
        session_id = result.get("sessionId") if isinstance(result, dict) else None
        if isinstance(session_id, str):
            if handle.closed:
                self._let_session_go(handle, session_id)
            else:
                self._claim(handle, session_id)
            for held in self._unclaimed.pop(session_id, []):
                self._route(held)
        if not self._opening_sessions():
            leftover, self._unclaimed = self._unclaimed, {}
            for messages in leftover.values():
                for held in messages:
                    self._route(held)

    def _opening_sessions(self) -> bool:
        return any(r.method == _SESSION_NEW for r in self._client_requests.values())

    def _route(self, message: _JsonObject) -> None:
        params = message.get("params")
        session_id = params.get("sessionId") if isinstance(params, dict) else None
        handle = self._routes.get(session_id) if isinstance(session_id, str) else None
        if handle is None and session_id not in self._released_sessions:
            if isinstance(session_id, str) and self._opening_sessions():
                self._unclaimed.setdefault(session_id, []).append(message)
                return
            if len(self.handles) == 1:
                (handle,) = self.handles
        if handle is None:
            logger.debug("acp[%s]: %s for no open session", self.name, message.get("method"))
            self._refuse(message)
            return
        if message.get("id") is not None:
            self._agent_requests[json.dumps(message["id"])] = (handle, message)
        self._deliver(handle, message)

    def _deliver(self, handle: AgentProcessHandle, message: _JsonObject) -> None:
        if not handle.closed:
            handle.stdout.feed_data((json.dumps(message) + "\n").encode())

    # ---- letting a session go ----

    def _detached_method(self) -> str | None:
        result = (self._initialize_answer or {}).get("result")
        capabilities = result.get("agentCapabilities") if isinstance(result, dict) else None
        declared = (
            capabilities.get(_SESSION_DETACHED_CAPABILITY)
            if isinstance(capabilities, dict)
            else None
        )
        method = declared.get("method") if isinstance(declared, dict) else None
        return method if isinstance(method, str) else None

    def _let_session_go(self, handle: AgentProcessHandle, session_id: str) -> None:
        """Stand in for the end of the process, as far as this one session can tell."""
        self._released_sessions.add(session_id)
        method = self._detached_method()
        if method is None:
            prompting = any(
                request.handle is handle and request.method == _SESSION_PROMPT
                for request in self._client_requests.values()
            )
            if not (handle.cancel_on_close and prompting):
                return
            method = "session/cancel"
        self._notify(method, {"sessionId": session_id})

    def _notify(self, method: str, params: _JsonObject) -> None:
        if not self.ended:
            self._write({"jsonrpc": "2.0", "method": method, "params": params})

    def _refuse(self, request: _JsonObject) -> None:
        """Answer a request nobody is left to answer, unless the agent drops it by itself."""
        if request.get("id") is None or self.ended or self._detached_method() is not None:
            return
        answer: _JsonObject = {"jsonrpc": "2.0", "id": request["id"]}
        if request.get("method") == _REQUEST_PERMISSION:
            answer["result"] = {"outcome": {"outcome": "cancelled"}}
        else:
            answer["error"] = {"code": -32000, "message": "omnigent: no client for this session"}
        self._write(answer)


class SharedAgentProcesses:
    """The agent processes of one harness worker, one per command and environment."""

    def __init__(self) -> None:
        self._agents: dict[object, _SharedAgent] = {}
        self._lock = asyncio.Lock()

    async def open(
        self, command: Sequence[str], env: Mapping[str, str], *, cancel_on_close: bool
    ) -> AgentProcessHandle:
        """A handle on the running process for *command* and *env*, started when there is none.

        It starts in the temporary directory, which outlives every conversation's workspace.
        """
        key = (tuple(command), frozenset(env.items()))
        async with self._lock:
            agent = self._agents.get(key)
            if agent is None or not agent.joinable:
                process = await asyncio.create_subprocess_exec(
                    *command,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=dict(env),
                    cwd=tempfile.gettempdir(),
                    limit=STREAM_LIMIT,
                    **_proc.spawn_kwargs(),
                )
                agent = self._agents[key] = _SharedAgent(process, command[0])
            handle = AgentProcessHandle(agent, cancel_on_close=cancel_on_close)
            agent.handles.add(handle)
            return handle
