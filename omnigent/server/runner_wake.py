"""Start a session's runner again for work the server holds: a control event or a message.

A runner leaves once its sessions' agents did, so a session at rest often has none. A
message starts one through the event route; this is the same start for the other callers,
and for a message its runner closed on.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import httpx

from omnigent.entities import Conversation
from omnigent.errors import OmnigentError
from omnigent.runner.transports.ws_tunnel.registry import RunnerIdleShutdownError
from omnigent.stores import ConversationStore

_logger = logging.getLogger(__name__)

# What a send raises when the runner never ran it: it was offline when the request was
# sent, or closed idle, which drops every request it had not answered.
RUNNER_NEVER_RAN_IT = (httpx.ConnectError, RunnerIdleShutdownError)

SendToRunner = Callable[[httpx.AsyncClient], Awaitable[httpx.Response]]


@dataclass(frozen=True)
class RunnerWaker:
    """The server state needed to start a session's runner outside a client's request."""

    app_state: Any
    conversation_store: ConversationStore
    runner_router: Any

    async def wake(self, conv: Conversation) -> tuple[httpx.AsyncClient | None, Conversation]:
        """
        Start *conv*'s runner and initialize the session on it, starting no turn.

        :param conv: The session row.
        :returns: ``(runner client, re-read row)``; the client is ``None`` when the
            session's host is offline or it has none.
        :raises OmnigentError: The host refused the launch, the runner did not finish
            initializing, or the session is served by another replica.
        """
        from omnigent.server.routes._sessions.orchestration import (
            _ensure_runner_session_initialized,
            ensure_runner_connected,
        )
        from omnigent.server.routes.sessions.routes_events import (
            _raise_if_runner_on_another_replica,
        )

        await _raise_if_runner_on_another_replica(conv, self.app_state, self.conversation_store)
        client, conv = await ensure_runner_connected(
            session_id=conv.id,
            conv=conv,
            app_state=self.app_state,
            conversation_store=self.conversation_store,
            runner_router=self.runner_router,
            raise_host_refusal=True,
        )
        if client is not None:
            await _ensure_runner_session_initialized(
                conv.id,
                conv,
                client,
                self.conversation_store,
                initializer=self._initializer,
                suppress_recovery_turn=True,
                require_success=True,
                trigger="runner_wake",
            )
        return client, conv

    async def send_message(
        self, conv: Conversation, client: httpx.AsyncClient, send: SendToRunner
    ) -> httpx.Response:
        """
        Send a stored message, once more on a new runner when this one closed on it.

        :param conv: The session row.
        :param client: The runner's client, as resolved for this message.
        :param send: Posts the message to the client it is given.
        :returns: The response of the runner that took it.
        :raises Exception: The first send's error when no runner could be started.
        """
        try:
            return await send(client)
        except RUNNER_NEVER_RAN_IT as exc:
            _logger.info(
                "Runner left as a message for session %s arrived; starting it again",
                conv.id,
                extra={"session_id": conv.id},
            )
            try:
                woken, conv = await self.wake(conv)
            except OmnigentError as wake_error:
                raise exc from wake_error
            if woken is None:
                raise
            if await self._resumed_from_history(conv, woken):
                return httpx.Response(202)
            return await send(woken)

    @property
    def _initializer(self) -> Any:
        return getattr(self.app_state, "runner_session_initializer", None)

    async def _resumed_from_history(self, conv: Conversation, client: httpx.AsyncClient) -> bool:
        """Whether the new runner's init already runs the stored message.

        The connect hook may have initialized the session first, without asking the
        runner to leave the trailing message to its sender.
        """
        if self._initializer is None:
            return False
        # The completed init's response: one init is shared per runner connection.
        response = await self._initializer.initialize(
            conv, client, timeout=30.0, suppress_recovery_turn=True, trigger="runner_wake"
        )
        try:
            return response.json().get("recovery_turn", "none") != "none"
        except (ValueError, AttributeError):
            return False
