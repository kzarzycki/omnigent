"""Pick a running turn up on a new worker when the shared one under it dies.

A worker that several conversations share takes all their turns down with it. For each,
:class:`TurnPickups` starts a worker again, sends the same prompt once more, and goes on with
the stream as if it had never broken: an agent that recognises the prompt shows its turn from
the start, and :class:`ReceivedTurn` drops what the conversation already has.

A turn on a worker of its own, or whose prompt may not be sent again, fails as it always did.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections import Counter
from collections.abc import AsyncIterator, Callable, Mapping
from typing import Any, TypeAlias

import httpx

from omnigent.inner.executor import SHARED_AGENT_LOST_CODE
from omnigent.runtime.harnesses.process_manager import HarnessProcessManager, stream_event

_logger = logging.getLogger(__name__)

_JsonObject: TypeAlias = dict[str, Any]  # type: ignore[explicit-any]

_RESENDABLE = "prompt.resendable"
_ENVELOPE = frozenset({"response.created", "response.in_progress"})
_TERMINAL = frozenset({"response.completed", "response.failed", "response.cancelled"})
_REASONING = frozenset({"response.reasoning_text.delta", "response.reasoning_summary_text.delta"})
_SUBAGENT = frozenset({"subagent.started", "subagent.tool_call", "subagent.completed"})
# Frames that a worker sends by itself, before its agent has the prompt.
_NOT_FROM_THE_AGENT = _ENVELOPE | {_RESENDABLE, "response.heartbeat"}
# Usage fields that add up over a turn; the others are gauges.
_ADDITIVE_USAGE = (
    "input_tokens",
    "output_tokens",
    "total_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
    "cost_usd",
)
_STOP_TIMEOUT_S = 60.0


class ReceivedTurn:
    """What a conversation received of its running turn, and what of a replay is new to it."""

    def __init__(self) -> None:
        self.response_id: str | None = None
        self.model: str | None = None
        self.open_cards: list[str] = []
        self._envelope: set[str] = set()
        self._text: list[str] = []
        self._reasoning: Counter[str] = Counter()
        self._items: set[tuple[object, ...]] = set()
        self._usage: dict[str, float] = {}
        self._replay_id: str | None = None
        # While a replay runs: the text still expected again, and what was held back of it.
        self._expected = ""
        self._held: list[_JsonObject] = []

    def start_replay(self) -> list[_JsonObject]:
        """Expect the turn again from its start; the events that close its open cards.

        The agent asks again for what those cards asked, so each would stay behind unanswered.
        """
        self._expected, self._held = "".join(self._text), []
        cards, self.open_cards = self.open_cards, []
        return [
            {
                "type": "response.elicitation_resolved",
                "elicitation_id": card,
                "reason": "unanswered",
            }
            for card in cards
        ]

    def take(self, event: _JsonObject) -> list[_JsonObject]:
        """Record *event*, and return what the conversation should get of it."""
        kind = event.get("type")
        if kind in _ENVELOPE:
            return self._take_envelope(event)
        if kind == "response.output_text.delta" and not event.get("message_id"):
            return self._take_text(event)
        if kind in _REASONING:
            return self._take_reasoning(event)
        if kind == "response.output_item.done" and isinstance(event.get("item"), dict):
            return self._take_item(event)
        if kind in _SUBAGENT:
            return self._once(event, (kind, event.get("child_key"), event.get("call_id")))
        if kind == "response.usage.delta" and isinstance(event.get("usage"), dict):
            return self._take_usage(event)
        if kind == "response.elicitation_request":
            self.open_cards.append(str(event.get("elicitation_id")))
        elif kind == "response.elicitation_resolved":
            with contextlib.suppress(ValueError):
                self.open_cards.remove(str(event.get("elicitation_id")))
        elif kind in _TERMINAL:
            return [self._as_one_turn(event)]
        return [event]

    def _take_envelope(self, event: _JsonObject) -> list[_JsonObject]:
        response = event.get("response") or {}
        if self.response_id is None:
            self.response_id, self.model = response.get("id"), response.get("model")
        elif response.get("id") != self.response_id:
            self._replay_id = response.get("id")
        if event["type"] in self._envelope:
            return []
        self._envelope.add(event["type"])
        return [self._renamed(event)]

    def _take_text(self, event: _JsonObject) -> list[_JsonObject]:
        delta = event.get("delta")
        if not isinstance(delta, str) or not self._expected:
            if isinstance(delta, str):
                self._text.append(delta)
            return [event]
        if self._expected.startswith(delta):
            self._expected = self._expected.removeprefix(delta)
            self._held.append(event)
            return []
        held, self._held = self._held, []
        expected, self._expected = self._expected, ""
        if delta.startswith(expected):
            event = {**event, "delta": delta.removeprefix(expected)}
            held = []
        # Otherwise the replay is another text: all of it is shown, since shown twice beats lost.
        shown = [*held, event]
        self._text.extend(part["delta"] for part in shown)
        return shown

    def _take_reasoning(self, event: _JsonObject) -> list[_JsonObject]:
        delta = str(event.get("delta"))
        if self._replay_id is None:
            self._reasoning[delta] += 1
        elif self._reasoning[delta] > 0:
            self._reasoning[delta] -= 1
            return []
        return [event]

    def _take_item(self, event: _JsonObject) -> list[_JsonObject]:
        item = event["item"]
        kind, call_id, status = item.get("type"), item.get("call_id"), item.get("status")
        event = self._renamed(event)
        if not call_id or status == "action_required":
            return [event]  # a call the worker waits on is always for the runner to make
        if kind == "function_call" and status != "completed":
            if (kind, call_id, "completed") in self._items:
                return []
        return self._once(event, (kind, call_id, status if kind == "function_call" else None))

    def _once(self, event: _JsonObject, key: tuple[object, ...]) -> list[_JsonObject]:
        if key in self._items:
            return []
        self._items.add(key)
        return [event]

    def _take_usage(self, event: _JsonObject) -> list[_JsonObject]:
        usage = event["usage"]
        if self._replay_id is None:
            for key in _ADDITIVE_USAGE:
                self._usage[key] = self._usage.get(key, 0) + (usage.get(key) or 0)
            return [event]
        usage = self._not_yet_counted(usage)
        return [{**event, "usage": usage}] if any(usage.get(k) for k in _ADDITIVE_USAGE) else []

    def _not_yet_counted(self, usage: Mapping[str, Any]) -> _JsonObject:  # type: ignore[explicit-any]
        """*usage* less what the conversation already counted of this turn."""
        left = dict(usage)
        for key in _ADDITIVE_USAGE:
            if value := left.get(key):
                counted = min(value, self._usage.get(key, 0))
                self._usage[key] = self._usage.get(key, 0) - counted
                left[key] = round(value - counted, 6)
        return left

    def _as_one_turn(self, event: _JsonObject) -> _JsonObject:
        """A terminal event as the end of the turn that started before the replay."""
        event = self._renamed(event)
        response = event.get("response")
        if self._replay_id is None or not isinstance(response, dict):
            return event
        if isinstance(usage := response.get("usage"), dict):
            event = {**event, "response": {**response, "usage": self._not_yet_counted(usage)}}
        return event

    def _renamed(self, event: _JsonObject) -> _JsonObject:
        """*event* under the id the turn started with."""
        if self._replay_id is None:
            return event
        for holder, key in (("response", "id"), ("item", "agent")):
            part = event.get(holder)
            if isinstance(part, dict) and part.get(key) == self._replay_id:
                event = {**event, holder: {**part, key: self.response_id}}
        return event


class TurnStream:
    """A turn's response, in the shape of the ``httpx`` one, that outlives its shared worker."""

    def __init__(
        self,
        pickups: TurnPickups,
        response: httpx.Response,
        client: httpx.AsyncClient,
        *,
        request: _TurnRequest,
        shared: bool,
        contexts: contextlib.AsyncExitStack,
    ) -> None:
        self.status_code = response.status_code
        # Where the turn runs now: what it waits for is answered here.
        self.client = client
        self._pickups = pickups
        self._response = response
        self._request = request
        self._shared = shared
        self._contexts = contexts
        self._received = ReceivedTurn()
        self._resendable = False
        self._picked_up = False
        self._ended = False
        # No agent is known to have the turn, so a stop would reach nobody.
        self._unconfirmed = False
        self._agent_lost = False
        self._left: list[httpx.AsyncClient] = []

    async def aiter_text(self) -> AsyncIterator[str]:
        """The turn's SSE text, across the death of a shared worker or its agent, once."""
        if not self._shared:
            async for chunk in self._response.aiter_text():
                yield chunk
            return
        try:
            async for frame in self._across_workers():
                yield frame
        except asyncio.CancelledError:
            self._stop_if_unconfirmed()
            raise

    async def moves_from(self, client: httpx.AsyncClient) -> bool:
        """Whether the turn left, or is about to leave, the worker behind *client*.

        What was running for that worker then has nobody to go to, which fails nothing.
        """
        if any(client is left for left in self._left):
            return True
        return self._may_pick_up() and await self._pickups.worker_died(self._request, client)

    def _may_pick_up(self) -> bool:
        return (
            self._shared
            and self._resendable
            and not self._picked_up
            and not self._ended
            and self._request.owned()
        )

    def _stop_if_unconfirmed(self) -> None:
        if self._unconfirmed and self._request.interrupted():
            self._unconfirmed = False
            self._pickups.stop_later(self._request)

    async def _across_workers(self) -> AsyncIterator[str]:
        while True:
            try:
                async for frame in self._frames():
                    yield frame
                if not self._agent_lost:
                    self._stop_if_unconfirmed()
                    return
            except httpx.HTTPError as exc:
                if not self._may_pick_up() or not await self._pickups.worker_died(
                    self._request, self.client
                ):
                    raise
                self._left.append(self.client)
                _logger.warning(
                    "shared worker of %s died mid-turn (%r); picking the turn up on a new one",
                    self._request.conversation_id,
                    exc,
                    extra={"session_id": self._request.conversation_id},
                )
            self._agent_lost, self._picked_up, self._unconfirmed = False, True, True
            self._request.on_lost()
            for closing in self._received.start_replay():
                yield _frame(closing)
            if not self._request.interrupted():
                await self._send_again()
            if self._request.interrupted():
                self._ended = True
                self._stop_if_unconfirmed()
                yield _frame(self._cancelled())
                return

    async def _send_again(self) -> None:
        manager, request = self._pickups.manager, self._request
        # Its lookup also forgets the dead worker's turn, which keeps the new worker from the
        # idle reaper.
        await manager.get_client(request.conversation_id, request.harness, env=request.env)
        if self._received.response_id is not None:
            manager.mark_in_flight(request.conversation_id, self._received.response_id)
        if request.interrupted():
            return
        self._response, self.client = await self._contexts.enter_async_context(
            self._pickups.open(request)
        )
        if self._response.status_code != 200:
            raise RuntimeError(
                f"the restarted worker refused the turn: HTTP {self._response.status_code}"
            )

    async def _frames(self) -> AsyncIterator[str]:
        """The current response's frames, less what the conversation already has."""
        async for raw, event in _events(self._response):
            if event is None:
                yield raw
                continue
            kind = event.get("type")
            if kind == _RESENDABLE:
                self._resendable = event.get("allowed") is True
                self._unconfirmed = self._unconfirmed or event.get("cancel_lost") is True
                continue
            if kind == "response.failed" and _error_code(event) == SHARED_AGENT_LOST_CODE:
                if self._may_pick_up():
                    self._agent_lost = True
                    continue
            if kind not in _NOT_FROM_THE_AGENT and kind != "response.cancelled":
                self._unconfirmed = False
            self._ended = self._ended or kind in _TERMINAL
            shown = self._received.take(event)
            if len(shown) == 1 and shown[0] is event:
                yield raw
            else:
                for new in shown:
                    yield _frame(new)

    def _cancelled(self) -> _JsonObject:
        return {
            "type": "response.cancelled",
            "response": {
                "id": self._received.response_id,
                "object": "response",
                "status": "cancelled",
                "model": self._received.model,
            },
        }


class _TurnRequest:
    """How a turn was sent, to send it again."""

    def __init__(
        self,
        conversation_id: str,
        harness: str,
        url: str,
        body: _JsonObject,
        env: dict[str, str] | None,
        *,
        headers: dict[str, str] | None = None,
        owned: Callable[[], bool],
        interrupted: Callable[[], bool],
        on_lost: Callable[[], None],
    ) -> None:
        self.conversation_id = conversation_id
        self.harness = harness
        self.url = url
        content = body.get("content")
        # The history in it grows with the turn, and only its last item names the prompt.
        self.body = {**body, "content": list(content)} if isinstance(content, list) else body
        self.env = env
        self.headers = headers
        self.owned = owned
        self.interrupted = interrupted
        self.on_lost = on_lost


class TurnPickups:
    """Opens the turns of one runner so that they outlive a shared worker."""

    def __init__(self, manager: HarnessProcessManager) -> None:
        self.manager = manager
        self._stops: dict[str, asyncio.Task[None]] = {}

    @contextlib.asynccontextmanager
    async def stream(
        self,
        conversation_id: str,
        harness: str,
        client: httpx.AsyncClient,
        url: str,
        *,
        json: _JsonObject,
        env: dict[str, str] | None,
        owned: Callable[[], bool],
        interrupted: Callable[[], bool],
        on_lost: Callable[[], None],
        headers: dict[str, str] | None = None,
    ) -> AsyncIterator[TurnStream]:
        """Send a turn as :func:`stream_event` does, and pick it up if its shared worker dies.

        :param owned: Whether the turn is still the conversation's live one.
        :param interrupted: Whether a person stopped it.
        :param on_lost: Called when the worker is gone, to drop what was running for it.
        :param headers: Extra headers of the turn, sent again when it is picked up.
        """
        if (stopping := self._stops.get(conversation_id)) is not None:
            await asyncio.wait({stopping})
        request = _TurnRequest(
            conversation_id,
            harness,
            url,
            json,
            env,
            headers=headers,
            owned=owned,
            interrupted=interrupted,
            on_lost=on_lost,
        )
        async with contextlib.AsyncExitStack() as contexts:
            response, client = await contexts.enter_async_context(
                self.open(request, client, body=json)
            )
            yield TurnStream(
                self,
                response,
                client,
                request=request,
                shared=response.status_code == 200 and self._is_shared(conversation_id),
                contexts=contexts,
            )

    def _is_shared(self, conversation_id: str) -> bool:
        check = getattr(self.manager, "on_shared_worker", None)
        return check is not None and check(conversation_id) is True

    async def worker_died(self, request: _TurnRequest, client: httpx.AsyncClient) -> bool:
        return await self.manager.shared_worker_died(request.conversation_id, client)

    @contextlib.asynccontextmanager
    async def open(
        self,
        request: _TurnRequest,
        client: httpx.AsyncClient | None = None,
        *,
        body: _JsonObject | None = None,
    ) -> AsyncIterator[tuple[httpx.Response, httpx.AsyncClient]]:
        """Send *request*; its response, and the client of the worker that took it.

        :param body: What to send for the first time; its copy in *request* is for later.
        """
        conversation_id = request.conversation_id
        if client is None:
            client = await self.manager.get_client(
                conversation_id, request.harness, env=request.env
            )
        async with contextlib.AsyncExitStack() as contexts:
            try:
                response = await contexts.enter_async_context(
                    self._send(request, client, body or request.body)
                )
            except httpx.ConnectError:
                # Nothing was sent: the worker died before this turn, a moment ago.
                if not self._is_shared(conversation_id) or not await self.worker_died(
                    request, client
                ):
                    raise
                client = await self.manager.get_client(
                    conversation_id, request.harness, env=request.env
                )
                response = await contexts.enter_async_context(
                    self._send(request, client, body or request.body)
                )
            if self._is_shared(conversation_id):
                # A worker that left before it took the turn was replaced on the way.
                client = self.manager.registered_client(conversation_id) or client
            yield response, client

    def _send(
        self, request: _TurnRequest, client: httpx.AsyncClient, body: _JsonObject
    ) -> contextlib.AbstractAsyncContextManager[httpx.Response]:
        return stream_event(
            self.manager,
            request.conversation_id,
            request.harness,
            client,
            request.url,
            json=body,
            env=request.env,
            headers=request.headers,
        )

    def stop_later(self, request: _TurnRequest) -> None:
        """Stop the agent's side of a turn that was cancelled while no worker held it.

        The agent's work outlives its worker, so the turn is picked up unseen, only to pass
        the stop on. The conversation's next turn waits for it.
        """
        if request.conversation_id in self._stops:
            return
        task = asyncio.create_task(self._stop(request), name=f"stop:{request.conversation_id}")
        self._stops[request.conversation_id] = task
        task.add_done_callback(lambda _: self._stops.pop(request.conversation_id, None))

    async def _stop(self, request: _TurnRequest) -> None:
        told = False
        try:
            async with (
                asyncio.timeout(_STOP_TIMEOUT_S),
                self.open(request) as (response, client),
            ):
                if response.status_code != 200:
                    return
                async for _, event in _events(response):
                    kind = (event or {}).get("type")
                    if kind in _TERMINAL:
                        return
                    if not told and kind is not None and kind not in _NOT_FROM_THE_AGENT:
                        told = True
                        await client.post(request.url, json={"type": "interrupt"}, timeout=10.0)
        except (TimeoutError, httpx.HTTPError, RuntimeError):
            _logger.warning(
                "could not stop the agent's side of a cancelled turn of %s",
                request.conversation_id,
                exc_info=True,
                extra={"session_id": request.conversation_id},
            )


async def _events(response: httpx.Response) -> AsyncIterator[tuple[str, _JsonObject | None]]:
    """The response's SSE frames, each with its event, or ``None`` for one without JSON data."""
    buffer = ""
    async for chunk in response.aiter_text():
        buffer += chunk
        while "\n\n" in buffer:
            frame, _, buffer = buffer.partition("\n\n")
            event = None
            for line in frame.split("\n"):
                if line.startswith("data:"):
                    with contextlib.suppress(ValueError):
                        event = json.loads(line[5:])
                    break
            yield frame + "\n\n", event if isinstance(event, dict) else None


def _frame(event: _JsonObject) -> str:
    return f"event: {event['type']}\ndata: {json.dumps(event)}\n\n"


def _error_code(event: _JsonObject) -> object:
    error = event.get("error") or (event.get("response") or {}).get("error")
    return error.get("code") if isinstance(error, dict) else None
