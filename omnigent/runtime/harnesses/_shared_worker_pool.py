"""The runner's side of a harness worker that serves several conversations.

:class:`HarnessProcessManager` keeps one entry per conversation. For an agent that opts in,
that entry's process is a :class:`SharedWorkerHandle`: ending it detaches the conversation from
the worker, and ends the worker only when no other conversation is attached.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import signal
import uuid
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any, Protocol

import httpx

from omnigent._platform import IS_WINDOWS
from omnigent.acp_cloud_environment import (
    ACP_SESSION_NEW_META_ENV_VAR,
    CLOUD_ENVIRONMENT_ENV_VAR,
    CLOUD_REF_ENV_VAR,
    CLOUD_REMOTE_URL_ENV_VAR,
)
from omnigent.debug_logging import SESSION_ID_ENV_VAR, SESSION_URL_ENV_VAR
from omnigent.inner import _proc
from omnigent.inner._subprocess_lifecycle import close_subprocess_transport
from omnigent.telemetry.surface import CLIENT_SURFACE_ENV_VAR

_logger = logging.getLogger(__name__)

# Set by the ACP spawn-env builder for an agent entry with ``shared_worker: true``.
ACP_SHARED_WORKER_ENV_VAR = "HARNESS_ACP_SHARED_WORKER"

# Selects the many-conversations app in ``_runner``.
SHARED_WORKER_FLAG = "--shared-worker"

# Where the worker takes a conversation in (PUT) and lets it go (DELETE), followed by
# ``/<conversation id>/<attachment>``. The attachment keeps a late DELETE from ending the
# conversation's next stay.
CONVERSATIONS_PATH = "/shared/conversations"

_OS_ENV_ENV_VAR = "HARNESS_ACP_OS_ENV"

# What differs between sessions of one agent. It travels with the attach request and never in
# the worker's environment. Any other difference gives the session a worker of its own.
PER_CONVERSATION_ENV_VARS = frozenset(
    {
        "HARNESS_ACP_CWD",
        "HARNESS_ACP_MODEL",
        "HARNESS_ACP_DEFAULT_MODEL",
        "HARNESS_ACP_PERMISSION_MODE",
        _OS_ENV_ENV_VAR,
        ACP_SESSION_NEW_META_ENV_VAR,
        CLOUD_ENVIRONMENT_ENV_VAR,
        CLOUD_REMOTE_URL_ENV_VAR,
        CLOUD_REF_ENV_VAR,
        SESSION_ID_ENV_VAR,
        SESSION_URL_ENV_VAR,
        CLIENT_SURFACE_ENV_VAR,
    }
)

_ATTACH_ATTEMPTS = 3
_ATTACH_TIMEOUT_S = 30.0
# A detach ends one conversation's turn and executor; the process manager's own grace period
# escalates before this does.
_DETACH_TIMEOUT_S = 20.0
# A broken stream is seen a moment before the exit of the process behind it.
_DEATH_SEEN_WITHIN_S = 5.0


class _Worker(Protocol):
    """What the pool needs of the process manager's entry for the real worker process."""

    process: Any  # type: ignore[explicit-any]
    endpoint: Any  # type: ignore[explicit-any]
    ending_file: Path | None

    def ending_file_exists(self) -> bool: ...


LaunchWorker = Callable[[str, str, dict[str, str]], Awaitable[_Worker]]


class _WorkerLeavingError(Exception):
    """The worker went away, or is about to, before it took the conversation in."""


def wants_shared_worker(harness: str, env: Mapping[str, str] | None) -> bool:
    """Whether a conversation with this spawn environment goes to a shared worker."""
    from omnigent.runner.session_limits import runner_has_session_slice

    return (
        not IS_WINDOWS
        and (harness == "acp" or harness.startswith("acp:"))
        and (env or {}).get(ACP_SHARED_WORKER_ENV_VAR) == "1"
        and not runner_has_session_slice()
    )


def _split_env(env: Mapping[str, str]) -> tuple[dict[str, str], dict[str, str]]:
    """``(shared, per conversation)`` halves of a spawn environment."""
    own = {name: value for name, value in env.items() if name in PER_CONVERSATION_ENV_VARS}
    return {name: value for name, value in env.items() if name not in own}, own


def _shared_policy(os_env: str | None) -> object:
    """The OS environment without its directory, which is the one field a session varies."""
    try:
        policy = json.loads(os_env) if os_env is not None else None
    except ValueError:
        return os_env
    return {**policy, "cwd": None} if isinstance(policy, dict) else policy


class _SharedWorker:
    """One real worker process and the conversations attached to it."""

    def __init__(self, entry: _Worker) -> None:
        self.entry = entry
        self.handles: set[SharedWorkerHandle] = set()
        self.retired = False

    @property
    def process(self) -> Any:  # type: ignore[explicit-any]
        return self.entry.process

    @property
    def leaving(self) -> bool:
        return self.process.returncode is not None or self.entry.ending_file_exists()

    @property
    def accepts(self) -> bool:
        socket_path = self.entry.endpoint.socket_path
        return not (self.retired or self.leaving) and socket_path.exists()

    async def request(
        self, method: str, handle: SharedWorkerHandle, timeout: float, body: object = None
    ) -> httpx.Response:
        # A client per call: attach and detach are rare, and no idle connection is left to age.
        async with httpx.AsyncClient(
            transport=self.entry.endpoint.make_transport(),
            base_url=self.entry.endpoint.base_url,
            timeout=timeout,
        ) as client:
            return await client.request(
                method,
                f"{CONVERSATIONS_PATH}/{handle.conversation_id}/{handle.attachment}",
                json=body,
            )

    def stop(self, *, force: bool = False) -> None:
        """End the real process tree; no conversation joins it from here on."""
        self.retired = True
        (_proc.kill_tree if force else _proc.terminate_tree)(self.process)

    def forget(self, handle: SharedWorkerHandle) -> None:
        """Drop *handle*'s entry, and what the worker left on disk after the last one."""
        self.handles.discard(handle)
        if self.handles or self.process.returncode is None:
            return
        with contextlib.suppress(Exception):
            close_subprocess_transport(self.process)
        with contextlib.suppress(OSError):
            self.entry.endpoint.cleanup()
        if self.entry.ending_file is not None:
            with contextlib.suppress(OSError):
                self.entry.ending_file.unlink()


class SharedWorkerEndpoint:
    """The worker's endpoint as one conversation's entry holds it.

    Closing that entry must not remove the socket the other conversations use.
    """

    def __init__(self, handle: SharedWorkerHandle) -> None:
        self._handle = handle
        self._endpoint = handle.worker.entry.endpoint
        self.socket_path: Path = self._endpoint.socket_path
        self.base_url: str = self._endpoint.base_url

    def make_transport(self) -> httpx.AsyncBaseTransport:
        return self._endpoint.make_transport()

    def cleanup(self) -> None:
        self._handle.worker.forget(self._handle)


class SharedWorkerHandle:
    """One conversation's hold on a shared worker, in the shape of its process.

    ``pid`` is ``None`` so that :mod:`omnigent.inner._proc` calls :meth:`terminate` and
    :meth:`kill` here instead of signalling the process tree the others run in.
    """

    pid: int | None = None

    def __init__(self, worker: _SharedWorker, conversation_id: str) -> None:
        self.worker = worker
        self.conversation_id = conversation_id
        self.attachment = uuid.uuid4().hex
        self.endpoint = SharedWorkerEndpoint(self)
        self._detach_task: asyncio.Task[None] | None = None
        self._detached_with: int | None = None
        self._detached = asyncio.Event()
        self._let_go = False  # ended from here, so its end is not the worker's death

    @property
    def returncode(self) -> int | None:
        if self._detached_with is not None:
            return self._detached_with
        return self.worker.process.returncode

    async def wait(self) -> int:
        waiters = [
            asyncio.ensure_future(self._detached.wait()),
            asyncio.ensure_future(self.worker.process.wait()),
        ]
        try:
            await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for waiter in waiters:
                waiter.cancel()
        code = self.returncode
        assert code is not None
        return code

    async def worker_died(self) -> bool:
        """Whether the worker ended under this conversation: not let go, nor left by itself."""
        if self._let_go:
            return False
        try:
            await asyncio.wait_for(self.worker.process.wait(), _DEATH_SEEN_WITHIN_S)
        except TimeoutError:
            return False
        return not (self._let_go or self.worker.entry.ending_file_exists())

    def terminate(self) -> None:
        """Detach; the last conversation out ends the worker."""
        if self.returncode is not None or self._detach_task is not None:
            return
        self._let_go = True
        self.worker.handles.discard(self)
        if self.worker.handles:
            self._detach_task = asyncio.create_task(self._detach())
        else:
            self.worker.stop()

    def kill(self) -> None:
        """Let go at once: the worker finishes a slow detach without anyone waiting for it."""
        if self.returncode is not None:
            return
        self._let_go = True
        self.worker.handles.discard(self)
        if self._detach_task is None and not self.worker.handles:
            self.worker.stop(force=True)
            return
        if self._detach_task is None:
            self._detach_task = asyncio.create_task(self._detach())
        self._finish(-int(getattr(signal, "SIGKILL", 9)))

    def abandon(self) -> None:
        """Let go of a worker that never took the conversation in."""
        self.worker.retired = True
        self.worker.handles.discard(self)
        if not (self.worker.handles or self.worker.leaving):
            self.worker.stop()

    def _finish(self, code: int) -> None:
        if self._detached_with is None:
            self._detached_with = code
            self._detached.set()

    async def _detach(self) -> None:
        try:
            response = await self.worker.request("DELETE", self, _DETACH_TIMEOUT_S)
            response.raise_for_status()
        except httpx.ReadTimeout:
            # It took the request, so nothing reaches the conversation in there any more.
            _logger.warning(
                "shared worker is slow to release conversation %s; leaving it to finish",
                self.conversation_id,
                extra={"session_id": self.conversation_id},
            )
        except httpx.HTTPError as exc:
            if not (self.worker.leaving or self.worker.retired):
                # The conversation would go on in there beside its successor and answer its
                # tool calls twice. Ending the worker fails the others' turns, which recover.
                _logger.error(
                    "shared worker did not release conversation %s (%r); ending the worker",
                    self.conversation_id,
                    exc,
                    extra={"session_id": self.conversation_id},
                )
                self.worker.stop()
        finally:
            self._finish(-int(signal.SIGTERM))


class SharedWorkerPool:
    """The shared workers of one process manager, one per set of common settings."""

    def __init__(self, launch: LaunchWorker) -> None:
        self._launch = launch
        self._workers: dict[str, _SharedWorker] = {}
        self._launch_locks: dict[str, asyncio.Lock] = {}
        # Every worker started here that may still run, for :meth:`close`.
        self._started: set[_SharedWorker] = set()

    async def attach(
        self, conversation_id: str, harness: str, env: Mapping[str, str]
    ) -> SharedWorkerHandle:
        """Attach a conversation to the worker for its settings, starting one when needed.

        :raises RuntimeError: If no worker could be started or take the conversation in.
        """
        shared_env, own_env = _split_env(env)
        policy = _shared_policy(own_env.get(_OS_ENV_ENV_VAR, os.environ.get(_OS_ENV_ENV_VAR)))
        key = json.dumps([harness, sorted(shared_env.items()), policy], sort_keys=True)
        for _ in range(_ATTACH_ATTEMPTS):
            handle = await self._hold_worker(key, conversation_id, harness, shared_env)
            try:
                await self._take_in(handle, own_env)
            except _WorkerLeavingError as exc:
                _logger.info(
                    "shared worker is leaving (%s); starting another for conversation %s",
                    exc,
                    conversation_id,
                )
                handle.abandon()
            except BaseException:
                handle.terminate()
                raise
            else:
                return handle
        raise RuntimeError(
            f"no shared {harness!r} worker stayed up to take conversation {conversation_id!r} in"
        )

    async def _hold_worker(
        self, key: str, conversation_id: str, harness: str, shared_env: dict[str, str]
    ) -> SharedWorkerHandle:
        """A handle on a running worker, counted at once so no other release ends it."""
        async with self._launch_locks.setdefault(key, asyncio.Lock()):
            worker = self._workers.get(key)
            if worker is None or not worker.accepts:
                # A fresh name: a worker on its way out may still hold its socket and marker.
                name = f"shared-{uuid.uuid4().hex[:12]}"
                worker = _SharedWorker(await self._launch(name, harness, shared_env))
                self._workers[key] = worker
                self._started = {w for w in self._started if w.process.returncode is None}
                self._started.add(worker)
            handle = SharedWorkerHandle(worker, conversation_id)
            worker.handles.add(handle)
            return handle

    @staticmethod
    async def _take_in(handle: SharedWorkerHandle, own_env: dict[str, str]) -> None:
        try:
            response = await handle.worker.request(
                "PUT", handle, _ATTACH_TIMEOUT_S, {"settings": own_env}
            )
        except httpx.TimeoutException as exc:
            raise RuntimeError("the shared worker did not answer an attach in time") from exc
        except httpx.TransportError as exc:
            raise _WorkerLeavingError(repr(exc)) from exc
        if response.status_code == httpx.codes.SERVICE_UNAVAILABLE:
            raise _WorkerLeavingError("it refused the conversation")
        if response.status_code >= 400:
            raise RuntimeError(f"the shared worker refused the conversation: {response.text}")

    async def close(self) -> None:
        """End every worker still running, as after an attach that was given up."""
        for worker in self._started:
            if worker.process.returncode is None:
                worker.stop(force=True)
                await worker.process.wait()
        self._started.clear()
        self._workers.clear()
