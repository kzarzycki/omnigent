"""One runner for the top-level sessions of an agent that opts in.

A host advertises its ACP agent entries with ``shared_worker: true``. Sessions of such an
agent on one host, with one owner and equal launch settings, are bound to one runner:

* :class:`Placement` finds or starts it, one launch at a time per set of settings, and is
  used wherever a runner is launched for a session.
* :func:`kept_by_others` and :func:`claim_end` let a session end its runner only when no
  other session outside its tree uses it.

The host has the last word: a join it can't honour starts a runner from the same frame. A
label on each session names its shared runner, so a restarted server finds it again.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import hashlib
import json
import logging
import time
import weakref
from collections import Counter
from collections.abc import Awaitable, Callable, Iterator, Mapping
from typing import TYPE_CHECKING, Any, TypeVar

import httpx

from omnigent.db.workspace_context import current_workspace_id
from omnigent.entities.conversation import Conversation
from omnigent.server import session_live_state
from omnigent.server.harness_telemetry import harness_telemetry_launch
from omnigent.server.session_revival import (
    is_session_intentionally_stopped,
    mark_session_intentionally_stopped,
)

if TYPE_CHECKING:
    from omnigent.server.host_registry import HostConnection, HostLaunchResult, HostRegistry
    from omnigent.spec.types import AgentSpec
    from omnigent.stores.conversation_store import ConversationStore

_logger = logging.getLogger(__name__)
_Task = TypeVar("_Task")

# ``<runner id>:<settings digest>``; it means nothing once the session has another runner.
SHARED_RUNNER_LABEL_KEY = "omnigent.shared_runner"
# How long a runner that never connected counts as starting. The host settles a wrong guess.
_BOOT_WINDOW_S = 60.0
_RELEASE_TIMEOUT_S = 60.0
# Telemetry attributes that name one session; each session's own init carries them.
_SESSION_ATTRIBUTES = frozenset(
    {"omnigent.session.id", "omnigent.root_session.id", "omnigent.project"}
)


@dataclasses.dataclass(frozen=True)
class _Key:
    """What sessions must have in common to share a runner."""

    agent: str
    digest: str


@dataclasses.dataclass
class _Started:
    runner_id: str
    at: float


class SharedRunners:
    """The shared runners this server knows, by the settings they were started with.

    :param is_online: Whether a runner's tunnel is connected here.
    :param attach: Relays a session's events from its runner, as connecting one does for
        the sessions bound to it by then.
    """

    def __init__(
        self,
        is_online: Callable[[str], bool],
        attach: Callable[[Conversation], Awaitable[None]],
    ) -> None:
        self.is_online = is_online
        self.attach = attach
        self._current: dict[str, _Started] = {}
        # custom-lint: disable-next=workspace-scoped-cache -- the key holds the workspace id
        self._locks: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()
        # Runners being ended: no session joins them. Ids are never reused.
        self.ended: set[str] = set()
        # Sessions about to be bound to a runner, and how many ever were.
        self.joining: Counter[str] = Counter()
        self.joined: Counter[str] = Counter()

    def lock(self, key: _Key) -> asyncio.Lock:
        return self._locks.setdefault(key.digest, asyncio.Lock())

    def note_started(self, key: _Key, runner_id: str) -> None:
        self._current[key.digest] = _Started(runner_id, time.monotonic())

    def usable(self, runner_id: str) -> bool:
        """Whether *runner_id* is connected, or was started here and is still booting."""
        if runner_id in self.ended:
            return False
        return self.is_online(runner_id) or self.starting(runner_id)

    def has_connected(self, runner_id: str) -> bool:
        """Whether *runner_id* is connected here, or ever was."""
        return (
            self.is_online(runner_id)
            or session_live_state.last_liveness_stamp(runner_id) is not None
        )

    def starting(self, runner_id: str) -> bool:
        """Whether *runner_id* was started here lately and has never connected."""
        return not self.has_connected(runner_id) and any(
            started.runner_id == runner_id and time.monotonic() - started.at < _BOOT_WINDOW_S
            for started in self._current.values()
        )

    async def running(
        self, key: _Key, host_conn: HostConnection, store: ConversationStore
    ) -> str | None:
        """The usable runner for *key*, looked up from its sessions after a server restart."""
        started = self._current.get(key.digest)
        if started is not None:
            return started.runner_id if self.usable(started.runner_id) else None
        for runner_id in host_conn.hello.runners:
            if not self.usable(runner_id):
                continue
            label = f"{runner_id}:{key.digest}"
            bound = await asyncio.to_thread(store.list_conversations_by_runner_id, runner_id)
            if any(conv.labels.get(SHARED_RUNNER_LABEL_KEY) == label for conv in bound):
                self.note_started(key, runner_id)
                return runner_id
        return None


# Sessions a message is being delivered to, counting its wait for a runner.
# custom-lint: disable-next=workspace-scoped-cache -- keys are globally unique session ids
_messages: Counter[str] = Counter()


@contextlib.contextmanager
def message_on_its_way(session_id: str, is_message: bool = True) -> Iterator[None]:
    """Mark that the block delivers a message to *session_id*, starting its runner if needed."""
    if not is_message:
        yield
        return
    _messages[session_id] += 1
    try:
        yield
    finally:
        _messages[session_id] -= 1
        if not _messages[session_id]:
            del _messages[session_id]


def announced(
    dispatch: Callable[[Conversation, _Task], Awaitable[None]],
) -> Callable[[Conversation, _Task], Awaitable[None]]:
    """*dispatch*, inside :func:`message_on_its_way` for its session."""

    async def run(conv: Conversation, task: _Task) -> None:
        with message_on_its_way(conv.id):
            await dispatch(conv, task)

    return run


def runs_a_message(conv: Conversation) -> bool:
    """Whether a message is about to run in *conv* on a shared runner.

    A runner that connects initializes every session bound to it, so for most of them that
    comes before their own message's delivery does. A recovery turn started then would run
    the saved message a second time.
    """
    label = (conv.labels or {}).get(SHARED_RUNNER_LABEL_KEY) or ""
    return _messages[conv.id] > 0 and label.startswith(f"{conv.runner_id}:")


def _registry(host_registry: Any) -> SharedRunners | None:
    """The app's :class:`SharedRunners`, or ``None`` where hosts are wired without it."""
    registry = getattr(host_registry, "shared_runners", None)
    return registry if isinstance(registry, SharedRunners) else None


def still_starting(host_registry: Any, runner_id: str | None) -> str | None:
    """*runner_id* if it is a shared runner that has yet to connect, for :class:`Placement`."""
    registry = _registry(host_registry)
    if registry is None or runner_id is None or not registry.starting(runner_id):
        return None
    return runner_id


def _load_spec(conv: Conversation) -> AgentSpec | None:
    from omnigent.runtime import get_agent_cache
    from omnigent.runtime._globals import _agent_store

    agent = _agent_store.get(conv.agent_id) if _agent_store and conv.agent_id else None
    if agent is None:
        return None
    return get_agent_cache().load_spec(
        agent.id, agent.bundle_location, expand_env=agent.operator_authored
    )


def _opted_in_agent(conv: Conversation, advertised: list[str]) -> tuple[str, object] | None:
    """``(slug, identity)`` of the session's agent entry when it opts in, else ``None``."""
    from omnigent.runtime.workflow import _may_share_acp_worker
    from omnigent.server.machine_access import spec_harness_id

    spec = _load_spec(conv)
    if spec is None or not _may_share_acp_worker(spec.os_env):
        return None
    harness = conv.harness_override or spec_harness_id(spec)
    if harness != "acp" and not harness.startswith("acp:"):
        return None
    slug = harness.partition(":")[2]
    embedded = spec.executor.config.get("acp_agent")
    if embedded is not None:
        # The bundle brings its own entry, whatever the host's entry of that name says.
        opted_in = isinstance(embedded, dict) and embedded.get("shared_worker") is True
        return (slug or "agent", embedded) if opted_in else None
    return (slug, slug) if slug in advertised else None


def shared_telemetry(decision: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """A launch's telemetry decision without what names the one session it was made for."""
    if decision is None:
        return None
    shared = dict(decision)
    attributes = shared.get("resource_attributes")
    if isinstance(attributes, dict):
        shared["resource_attributes"] = {
            name: value for name, value in attributes.items() if name not in _SESSION_ATTRIBUTES
        }
    return shared


async def _key_for(
    conv: Conversation,
    host_conn: HostConnection,
    host_registry: HostRegistry,
    store: ConversationStore,
) -> _Key | None:
    """The settings *conv* shares a runner on, or ``None`` when it gets one of its own.

    Everything the launch frame fixes for the runner's whole process is in it.
    """
    advertised = host_conn.hello.shared_worker_agents
    if advertised is None or conv.parent_conversation_id is not None or not conv.workspace:
        return None
    try:
        agent = await asyncio.to_thread(_opted_in_agent, conv, advertised)
    except Exception:
        _logger.warning(
            "Could not read whether the agent of session %s shares a runner; "
            "starting one of its own",
            conv.id,
            exc_info=True,
            extra={"session_id": conv.id},
        )
        return None
    if agent is None:
        return None
    owner = await asyncio.to_thread(store.get_session_owner, conv.id, owner_only=True)
    if owner is None and host_conn.owner is not None:
        return None
    telemetry = shared_telemetry(
        await asyncio.to_thread(
            harness_telemetry_launch, conv, host_conn.hello.capabilities, store
        )
    )
    slug, identity = agent
    settings = {
        "omnigent_workspace": current_workspace_id(),
        "host": host_conn.host_id,
        "host_owner": host_conn.owner,
        "owner": owner,
        "agent": [slug, identity],
        "inference": (conv.inference_snapshot or {}).get("runtime_config"),
        "thinking": await asyncio.to_thread(host_registry.thinking_summaries, conv),
        "autocompact": getattr(host_registry, "autocompact_tokens", None),
        "mcp_disabled": host_registry.mcp_disabled_servers_active_harnesses(),
        "telemetry": telemetry,
        # The host decides an excluded repository from the workspace, for the whole process.
        "repository": conv.workspace if (telemetry or {}).get("exclude_repos") else None,
    }
    digest = hashlib.sha256(json.dumps(settings, sort_keys=True, default=str).encode())
    return _Key(slug, digest.hexdigest()[:32])


def give_up(host_registry: Any, runner_id: str) -> bool:
    """Have no more sessions join *runner_id*, a shared runner its session waited for in vain.

    A runner can be alive and stuck, which the host reports like one that is booting. Its age
    does not matter, nor whether another session gave up on it first: each session that waited
    for it launches again, and they meet on the runner that replaces it.

    :param runner_id: A runner :func:`still_starting` named before the wait.
    :returns: Whether it has still never connected, so the caller should launch again.
    """
    registry = _registry(host_registry)
    if registry is None or registry.has_connected(runner_id):
        return False
    registry.ended.add(runner_id)
    return True


class Placement:
    """Where one launch puts its session; a runner of its own unless the agent opts in.

    Enter it around the launch: the settings' lock is held from :meth:`choose` until the
    host has answered, so sessions launched together end on one runner.

    :param starting: The session's own runner, if it was still starting when this launch was
        asked for. The session stays on it: the others would keep it beside a new one.
    :param rejoin_own: The session stays on its own runner if that has connected: the launch
        is for a runner found missing, not to replace one.
    """

    def __init__(
        self, host_registry: Any, *, starting: str | None = None, rejoin_own: bool = False
    ) -> None:
        self._starting = starting
        self._rejoin_own = rejoin_own
        self._host_registry = host_registry
        self._registry = _registry(host_registry)
        self._store: ConversationStore | None = None
        self._key: _Key | None = None
        self._lock: asyncio.Lock | None = None
        self.join_runner_id: str | None = None

    async def __aenter__(self) -> Placement:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        if self.join_runner_id is not None and self._registry is not None:
            self._registry.joining[self.join_runner_id] -= 1
        if self._lock is not None:
            self._lock.release()
            self._lock = None

    async def choose(
        self,
        conv: Conversation,
        host_conn: HostConnection,
        store: ConversationStore,
        new_runner_id: str,
        *,
        private: bool = False,
    ) -> str:
        """The runner to bind *conv* to: a running shared one, else *new_runner_id*.

        :param private: The launch carries this session's own environment, so it never shares.
        """
        registry = self._registry
        if registry is None or private:
            return new_runner_id
        key = await _key_for(conv, host_conn, self._host_registry, store)
        if key is None:
            return new_runner_id
        self._key, self._store = key, store
        lock = registry.lock(key)
        await lock.acquire()
        self._lock = lock
        running = await registry.running(key, host_conn, store)
        # The session's own runner was found missing: it is joined again only if it is
        # still starting, or has connected since. ``usable`` rules out one that is leaving.
        may_join = (
            running != conv.runner_id
            or running == self._starting
            or (self._rejoin_own and running is not None and registry.is_online(running))
        )
        if running is not None and may_join and registry.usable(running):
            registry.joining[running] += 1
            registry.joined[running] += 1
            self.join_runner_id = running
        else:
            registry.note_started(key, new_runner_id)
        runner_id = self.join_runner_id or new_runner_id
        await self._label(conv.id, runner_id)
        return runner_id

    async def _label(self, session_id: str, runner_id: str) -> None:
        assert self._store is not None and self._key is not None
        await asyncio.to_thread(
            self._store.set_labels,
            session_id,
            {SHARED_RUNNER_LABEL_KEY: f"{runner_id}:{self._key.digest}"},
        )

    @property
    def shared_agent(self) -> str | None:
        """The launch frame's ``shared_agent``, beside :attr:`join_runner_id`."""
        return None if self._key is None else self._key.agent

    def telemetry(self, decision: dict[str, Any] | None) -> dict[str, Any] | None:
        return decision if self._key is None else shared_telemetry(decision)

    async def settle(self, session_id: str, result: HostLaunchResult) -> str | None:
        """The runner the host started instead of the one joined, now bound, else ``None``."""
        if self.join_runner_id is None or result.get("status") != "launched":
            return None
        assert self._registry is not None and self._key is not None and self._store is not None
        started = result.get("runner_id")
        if started is None or started == self.join_runner_id:
            # The row may still carry its previous runner's liveness stamp.
            if self._registry.is_online(self.join_runner_id):
                session_live_state.touch_runner_liveness([self.join_runner_id], force=True)
                bound = await asyncio.to_thread(self._store.get_conversation, session_id)
                if bound is not None and bound.runner_id == self.join_runner_id:
                    await self._registry.attach(bound)
            else:
                await asyncio.to_thread(self._store.clear_runner_liveness, self.join_runner_id)
            return None
        self._registry.note_started(self._key, started)
        await self._label(session_id, started)
        await asyncio.to_thread(
            self._store.replace_runner_id,
            session_id,
            started,
            expected_runner_id=self.join_runner_id,
        )
        return started

    def left(self, runner_id: str) -> bool:
        """Whether the runner joined went away while the session was being bound to it."""
        return (
            self._registry is not None
            and self.join_runner_id == runner_id
            and not self._registry.usable(runner_id)
        )


def _others_use(conv: Conversation, bound: list[Conversation]) -> bool | None:
    """Whether a session outside *conv*'s tree uses its runner; ``None`` if it isn't shared."""
    runner_id = conv.runner_id
    prefix = f"{runner_id}:"
    if not any(
        (row.labels.get(SHARED_RUNNER_LABEL_KEY) or "").startswith(prefix) for row in bound
    ):
        return None
    left = {
        row.id
        for row in bound
        if row.archived or is_session_intentionally_stopped(row.id, runner_id, labels=row.labels)
    }
    return any(
        row.root_conversation_id != conv.root_conversation_id
        and row.id not in left
        and row.root_conversation_id not in left
        for row in bound
    )


async def _read_others(conv: Conversation, store: ConversationStore) -> bool | None:
    assert conv.runner_id is not None
    try:
        bound = await asyncio.to_thread(store.list_conversations_by_runner_id, conv.runner_id)
        return _others_use(conv, list(bound))
    except Exception:
        # Unreadable: a runner known to be shared stays up, any other ends as before.
        label = (conv.labels or {}).get(SHARED_RUNNER_LABEL_KEY) or ""
        shared = label.startswith(f"{conv.runner_id}:")
        _logger.warning(
            "Could not read who else uses runner %s; %s",
            conv.runner_id,
            "leaving it up" if shared else "treating it as this session's own",
            exc_info=True,
            extra={"session_id": conv.id},
        )
        return True if shared else None


async def kept_by_others(conv: Conversation, store: ConversationStore) -> bool:
    """Whether *conv*'s runner is shared and a session outside its tree still uses it."""
    return conv.runner_id is not None and await _read_others(conv, store) is True


async def claim_end(
    conv: Conversation | None, runner_id: str, host_registry: Any, store: ConversationStore
) -> bool:
    """Whether *runner_id* may be ended on *conv*'s behalf; if so no session joins it any more.

    ``True`` for every runner that isn't shared. A session being bound meanwhile keeps it.
    """
    if conv is None:
        return True
    conv = dataclasses.replace(conv, runner_id=runner_id)
    registry = _registry(host_registry)
    while True:
        joined = registry.joined[runner_id] if registry is not None else 0
        others = await _read_others(conv, store)
        if others is None:
            return True
        if others:
            return False
        if registry is None:
            return True
        if registry.joining[runner_id] > 0:
            return False
        if registry.joined[runner_id] == joined:
            registry.ended.add(runner_id)
            return True


async def release_session(client: httpx.AsyncClient | None, session_id: str) -> None:
    """End what *session_id* holds on a runner that stays up; best effort."""
    if client is None:
        return
    try:
        response = await client.delete(f"/v1/sessions/{session_id}", timeout=_RELEASE_TIMEOUT_S)
        response.raise_for_status()
    except (httpx.HTTPError, ConnectionError):
        _logger.warning(
            "Shared runner did not release session %s",
            session_id,
            exc_info=True,
            extra={"session_id": session_id},
        )


async def release_descendants(
    conv: Conversation, store: ConversationStore, runner_router: Any, *, stopped: bool = False
) -> None:
    """End *conv*'s sub-agents on a runner that stays up for other sessions; best effort.

    They end with the runner when it isn't shared.

    :param stopped: A person stopped *conv*, so nothing revives its running sub-agents.
    """
    if not await kept_by_others(conv, store):
        return
    from omnigent.errors import OmnigentError
    from omnigent.server.routes._sessions.orchestration import (
        _collect_descendant_conversation_ids,
    )
    from omnigent.server.routes.sessions import _get_runner_client, _stop_session_via_runner

    descendants = await asyncio.to_thread(
        store.get_conversations, await _collect_descendant_conversation_ids(store, conv.id)
    )
    for child in descendants.values():
        if child.runner_id != conv.runner_id:
            continue
        if stopped and child.live_status in ("running", "waiting"):
            await asyncio.to_thread(
                mark_session_intentionally_stopped, child.id, child.runner_id, store
            )
        with contextlib.suppress(OmnigentError):
            await _stop_session_via_runner(child.id, runner_router)
        client = await _get_runner_client(child.id, runner_router, for_control=True)
        await release_session(client, child.id)
