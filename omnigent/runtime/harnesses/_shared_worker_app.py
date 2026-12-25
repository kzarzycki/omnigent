"""The worker's side of a harness process that serves several conversations.

One ASGI app on the worker's socket holds a complete harness app per conversation, so everything
below it (scaffold, executor adapter, executor) still serves exactly one. The conversations'
executors share the agent process through :class:`SharedAgentProcesses`.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import logging
import os
from collections import ChainMap
from collections.abc import Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass

from fastapi import FastAPI
from starlette.responses import JSONResponse, Response
from starlette.types import Message, Receive, Scope, Send

from omnigent.inner.acp_harness import _end_this_worker
from omnigent.inner.acp_shared_process import AgentProcessHandle, SharedAgentProcesses
from omnigent.runtime.harnesses._shared_worker_pool import CONVERSATIONS_PATH

_logger = logging.getLogger(__name__)

_SESSIONS_PREFIX = "/v1/sessions/"


@dataclass(eq=False)
class _Conversation:
    """One attached conversation: its harness app, and what it is doing."""

    app: FastAPI
    attachment: str
    lifespan: AbstractAsyncContextManager[Mapping[str, object] | None]
    requests: int = 0  # being served now; a turn is one for as long as it streams
    agent: AgentProcessHandle | None = None
    left_idle: bool = False  # its executor reported the agent's idle exit

    def holds_worker(self, idle_status: int | None) -> bool:
        """Whether this conversation still needs the worker when others' agent left idle."""
        if self.requests:
            return True
        if self.agent is None or self.agent.closed or self.left_idle:
            return False
        # Its agent runs, or left with the others and its executor is about to say so.
        return self.agent.returncode is None or self.agent.returncode == idle_status


class SharedWorkerApp:
    """Route each conversation's requests to its own harness app."""

    def __init__(self, harness: str, module_path: str) -> None:
        self._harness = harness
        self._create_app = importlib.import_module(module_path).create_app
        self._agents = SharedAgentProcesses()
        self._conversations: dict[str, _Conversation] = {}
        self._detaching: dict[str, asyncio.Task[None]] = {}
        self._ending = False

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self._run_lifespan(receive, send)
            return
        if scope["type"] != "http":
            return
        path: str = scope["path"]
        if path == "/health":
            await JSONResponse({"status": "ok"})(scope, receive, send)
        elif path.startswith(f"{CONVERSATIONS_PATH}/"):
            target = path.removeprefix(f"{CONVERSATIONS_PATH}/")
            response = await self._attach_or_detach(scope["method"], target, receive)
            await response(scope, receive, send)
        else:
            await self._forward(path, scope, receive, send)

    async def _forward(self, path: str, scope: Scope, receive: Receive, send: Send) -> None:
        conversation_id = path.removeprefix(_SESSIONS_PREFIX).partition("/")[0]
        conversation = self._conversations.get(conversation_id)
        if self._ending:
            # The runner sends what a leaving worker refused to the next one.
            refusal = JSONResponse({"detail": "the worker is leaving"}, status_code=503)
            await refusal(scope, receive, send)
            return
        if not path.startswith(_SESSIONS_PREFIX) or conversation is None:
            refusal = JSONResponse({"detail": "conversation not attached"}, status_code=404)
            await refusal(scope, receive, send)
            return
        conversation.requests += 1
        try:
            await conversation.app(scope, receive, send)
        finally:
            conversation.requests -= 1
            self._end_if_all_idle()

    # ---- attach and detach ----

    async def _attach_or_detach(self, method: str, target: str, receive: Receive) -> Response:
        conversation_id, _, attachment = target.rpartition("/")
        if method == "DELETE":
            conversation = self._conversations.get(conversation_id)
            if conversation is None or conversation.attachment == attachment:
                await self._detach(conversation_id)
                self._end_if_all_idle()
            return Response(status_code=204)
        if method != "PUT":
            return Response(status_code=405)
        body = b""
        while True:
            message = await receive()
            body += message.get("body", b"")
            if not message.get("more_body"):
                break
        settings: dict[str, str] = json.loads(body)["settings"]
        # One that was let go without waiting may still be shutting down in here.
        await self._detach(conversation_id)
        if self._ending:
            return JSONResponse({"detail": "the worker is leaving"}, status_code=503)
        try:
            await self._attach(conversation_id, attachment, settings)
        except Exception as exc:
            _logger.exception("could not attach conversation %s", conversation_id)
            return JSONResponse({"detail": str(exc)}, status_code=500)
        return Response(status_code=204)

    async def _attach(
        self, conversation_id: str, attachment: str, settings: dict[str, str]
    ) -> None:
        conversation: _Conversation

        async def open_agent(
            command: Sequence[str], env: Mapping[str, str], *, cancel_on_close: bool
        ) -> AgentProcessHandle:
            conversation.left_idle = False
            handle = await self._agents.open(command, env, cancel_on_close=cancel_on_close)
            conversation.agent = handle
            return handle

        def agent_left_idle() -> None:
            conversation.left_idle = True
            self._end_if_all_idle()

        app = self._create_app(
            settings=ChainMap(settings, os.environ),
            open_shared_process=open_agent,
            on_idle_exit=agent_left_idle,
        )
        app.state.conversation_id = conversation_id
        app.state.harness = self._harness
        app.state.harness_auth_token = None
        conversation = _Conversation(
            app=app, attachment=attachment, lifespan=app.router.lifespan_context(app)
        )
        await conversation.lifespan.__aenter__()
        self._conversations[conversation_id] = conversation

    async def _detach(self, conversation_id: str) -> None:
        """Shut one conversation's app down, to the end even if the caller stops waiting."""
        conversation = self._conversations.pop(conversation_id, None)
        if conversation is not None:
            task = asyncio.create_task(self._shut_down(conversation_id, conversation))
            self._detaching[conversation_id] = task
        running = self._detaching.get(conversation_id)
        if running is not None:
            await asyncio.shield(running)

    async def _shut_down(self, conversation_id: str, conversation: _Conversation) -> None:
        try:
            await conversation.lifespan.__aexit__(None, None, None)
        except Exception:
            _logger.exception("conversation %s did not shut down cleanly", conversation_id)
        finally:
            self._detaching.pop(conversation_id, None)

    # ---- the worker's own life ----

    def _end_if_all_idle(self) -> None:
        """End the worker once its agent has left idle and no conversation needs either."""
        if self._ending:
            return
        conversations = list(self._conversations.values())
        idle_status = next(
            (c.agent.returncode for c in conversations if c.left_idle and c.agent is not None),
            None,
        )
        if idle_status is None or any(c.holds_worker(idle_status) for c in conversations):
            return
        self._ending = True
        _end_this_worker()

    async def _run_lifespan(self, receive: Receive, send: Send) -> None:
        message: Message = await receive()
        assert message["type"] == "lifespan.startup"
        await send({"type": "lifespan.startup.complete"})
        await receive()
        self._ending = True
        await asyncio.gather(
            *(self._detach(conversation_id) for conversation_id in list(self._conversations)),
            *(asyncio.shield(task) for task in list(self._detaching.values())),
        )
        await send({"type": "lifespan.shutdown.complete"})
