"""``harness: acp`` wrap (the generic Agent Client Protocol harness).

Thin module exposing :func:`create_app` — the entry point the shared
:mod:`omnigent.runtime.harnesses._runner` invokes after the parent process
resolves ``"acp"`` (or ``"acp:<slug>"``) to this module.

Wraps an :class:`omnigent.inner.acp_executor.AcpExecutor`, which drives *any*
ACP agent command over the Agent Client Protocol — the vendor-agnostic
counterpart to the ``goose`` / ``qwen`` wraps. Which agent runs is decided by
the spawn-env the runner passes (see
:func:`omnigent.runtime.workflow._build_acp_spawn_env`), which resolves the
picked ``acp:<slug>`` to a user-configured command in the ``acp:`` config block.

Auth is each agent's own (the user logs into their agent via its own CLI);
Omnigent stores no credential. Tool approvals surface as web elicitation cards
via ``session/request_permission`` (bridges the :class:`ExecutorAdapter` installs).

Env vars read at startup:

- ``HARNESS_ACP_COMMAND`` (required): the command to launch, e.g.
  ``"gemini --experimental-acp"``. Missing → a request-time error.
- ``HARNESS_ACP_NAME``: display label for logs / elicitation cards.
- ``HARNESS_ACP_MODEL``: optional model id (only sent when the agent is
  configured to accept one in ``session/new``).
- ``HARNESS_ACP_DEFAULT_MODEL``: model restored when an override is cleared.
  Empty uses the ACP session's initial model; unset uses the launch model.
- ``HARNESS_ACP_MODEL_LIST``: comma-separated curated model ids from the agent's
  explicitly bound provider. When set, warm model switches to ids outside
  the list are withheld; unset means any model the agent accepts.
- ``HARNESS_ACP_ENV_UNSET``: comma-separated environment variable *names* to
  strip from the spawn env handed to the vendor CLI (operator-declared, e.g.
  dummy tokens for other providers that would activate the CLI's built-ins).
  Names only — unset means no scrubbing.
- ``HARNESS_ACP_SESSION_ID_MODE``: ``server`` (default) or ``client``.
- ``HARNESS_ACP_SEND_MODEL``: ``"1"`` to send the model in ``session/new``.
- ``HARNESS_ACP_OMNIGENT_MCP``: ``"0"`` to disable Omnigent's MCP relay;
  ``session/new`` still receives an empty ``mcpServers`` array.
- ``HARNESS_ACP_OS_ENV``: JSON-encoded :class:`OSEnvSpec`. When unset, falls
  back to ``caller_process`` + ``sandbox=none``.
- ``HARNESS_ACP_ENV_PASSTHROUGH``: comma-separated environment variable *names*
  the agent may read at spawn (the spawn env is otherwise deny-by-default, so an
  agent authenticating from a variable needs it named here). Names only — each
  value is read from this process's own environment.
- ``HARNESS_ACP_PROMPT_TIMEOUT_S``: optional idle (time-without-progress) deadline in
  seconds for a prompt turn (default 300); must be positive and finite or the child aborts.
- ``HARNESS_ACP_PERMISSION_MODE``: Omnigent permission stance, ``auto`` (default) or
  ``bypassPermissions`` — the latter skips the approval card for a tool call no
  policy had an opinion on, so a headless agent runs without parking on prompts.
- ``HARNESS_ACP_INJECT_SYSTEM_PROMPT``: ``"0"`` to skip folding the Omnigent system
  prompt into the first ACP turn. Recommended for Pi-fork agents (e.g. ``omp``) that
  fully own their own system prompt — prepending Omnigent's text can cause the agent's
  internal Claude model to emit XML tool-call fragments when no MCP relay is backing the
  described tools (see ``omnigent_mcp``). Defaults to ``"1"`` (inject).
- ``HARNESS_ACP_SCRUB_OUTPUT``: ``"1"`` to scrub secret-looking environment values,
  auth JSON fields, and known token prefixes from streamed session/tool output.
  Enabled automatically for cloud ACP harnesses; defaults to ``"0"``.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import signal
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from fastapi import FastAPI

from omnigent.cli_invocation import cli_invocation
from omnigent.inner.acp_executor import AcpAgentConfig, AcpExecutor
from omnigent.inner.acp_extension import AcpExtension, generic_acp_extension
from omnigent.inner.acp_shared_process import OpenAgentProcess
from omnigent.inner.datamodel import OSEnvSpec
from omnigent.inner.executor import Executor
from omnigent.inner.os_env_serialization import resolve_harness_os_env
from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter

_logger = logging.getLogger(__name__)

_ENV_COMMAND = "HARNESS_ACP_COMMAND"
_ENV_NAME = "HARNESS_ACP_NAME"
_ENV_MODEL = "HARNESS_ACP_MODEL"
_ENV_DEFAULT_MODEL = "HARNESS_ACP_DEFAULT_MODEL"
_ENV_MODEL_LIST = "HARNESS_ACP_MODEL_LIST"
_ENV_ENV_UNSET = "HARNESS_ACP_ENV_UNSET"
_ENV_SESSION_ID_MODE = "HARNESS_ACP_SESSION_ID_MODE"
_ENV_SEND_MODEL = "HARNESS_ACP_SEND_MODEL"
_ENV_OMNIGENT_MCP = "HARNESS_ACP_OMNIGENT_MCP"
_ENV_INJECT_SYSTEM_PROMPT = "HARNESS_ACP_INJECT_SYSTEM_PROMPT"
_ENV_CANCEL_ON_ABANDON = "HARNESS_ACP_CANCEL_ON_ABANDON"
_ENV_CWD = "HARNESS_ACP_CWD"
_ENV_OS_ENV = "HARNESS_ACP_OS_ENV"
_ENV_ENV_PASSTHROUGH = "HARNESS_ACP_ENV_PASSTHROUGH"
_ENV_PERMISSION_MODE = "HARNESS_ACP_PERMISSION_MODE"
_ENV_SESSION_NEW_META = "HARNESS_ACP_SESSION_NEW_META"
_ENV_SCRUB_OUTPUT = "HARNESS_ACP_SCRUB_OUTPUT"
_DEFAULT_PERMISSION_MODE = "auto"


def _env_enabled(name: str, settings: Mapping[str, str], *, default: bool) -> bool:
    raw = settings.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_passthrough_names(settings: Mapping[str, str]) -> tuple[str, ...]:
    """Variable names the configured agent may read, from the spawn env.

    Comma-separated names (never values — the parent forwards only names, and
    the value is read from this process's own environment at spawn).
    """
    raw = settings.get(_ENV_ENV_PASSTHROUGH, "")
    return tuple(part.strip() for part in raw.split(",") if part.strip())


def _csv_names(env_name: str, settings: Mapping[str, str]) -> tuple[str, ...]:
    """Parse a comma-separated, deduplicated name list from the env."""
    raw = settings.get(env_name, "")
    names: list[str] = []
    for part in raw.split(","):
        name = part.strip()
        if name and name not in names:
            names.append(name)
    return tuple(names)


def _resolve_os_env(settings: Mapping[str, str] | None = None) -> OSEnvSpec:
    """Decode the supplied policy without downgrading malformed configuration."""
    return resolve_harness_os_env(_ENV_OS_ENV, settings)


def _parse_session_new_meta(settings: Mapping[str, str]) -> dict[str, Any] | None:
    """Parse optional JSON ``_meta`` payload for ``session/new``."""
    raw = settings.get(_ENV_SESSION_NEW_META, "").strip()
    if not raw:
        return None
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise RuntimeError(f"{_ENV_SESSION_NEW_META} must be a JSON object")
    return parsed or None


def _build_acp_executor(
    extension: AcpExtension | None = None,
    *,
    settings: Mapping[str, str] | None = None,
    open_shared_process: OpenAgentProcess | None = None,
    on_idle_exit: Callable[[], None] | None = None,
) -> Executor:
    """Construct an :class:`AcpExecutor` from env-var config (lazily, on first turn).

    :param extension: Vendor behavior to inject, from the calling wrap. Defaults
        to :func:`generic_acp_extension` for the generic ``acp`` harness.
    :param settings: The ``HARNESS_ACP_*`` values. Defaults to ``os.environ``; a worker that
        serves several conversations passes each one's own.
    :param open_shared_process: See :class:`AcpExecutor`; ``None`` gives it its own process.
    :param on_idle_exit: Called when the agent has left idle. Defaults to ending this worker.
    """
    if settings is None:
        settings = os.environ
    command = settings.get(_ENV_COMMAND, "").strip()
    if not command:
        raise RuntimeError(
            f"{_ENV_COMMAND} is not set — no ACP agent command configured. "
            f"Add one via `{cli_invocation()} setup` → configure harnesses → Custom ACP agent."
        )
    name = settings.get(_ENV_NAME, "").strip() or "ACP agent"
    model = settings.get(_ENV_MODEL, "").strip() or None
    session_id_mode = settings.get(_ENV_SESSION_ID_MODE, "").strip() or "server"
    send_model = _env_enabled(_ENV_SEND_MODEL, settings, default=False)
    omnigent_mcp = _env_enabled(_ENV_OMNIGENT_MCP, settings, default=True)
    inject_system_prompt = _env_enabled(_ENV_INJECT_SYSTEM_PROMPT, settings, default=True)
    cwd = settings.get(_ENV_CWD) or settings.get("OMNIGENT_RUNNER_WORKSPACE") or None
    permission_mode = settings.get(_ENV_PERMISSION_MODE, "").strip() or _DEFAULT_PERMISSION_MODE

    config = AcpAgentConfig(
        command=command,
        name=name,
        model=model,
        default_model=settings.get(_ENV_DEFAULT_MODEL),
        session_id_mode=session_id_mode,
        send_model_in_session_new=send_model,
        omnigent_mcp=omnigent_mcp,
        env_passthrough=_env_passthrough_names(settings),
        available_models=_csv_names(_ENV_MODEL_LIST, settings),
        env_unset=_csv_names(_ENV_ENV_UNSET, settings),
        permission_mode=permission_mode,
        inject_system_prompt=inject_system_prompt,
        cancel_on_abandon=_env_enabled(_ENV_CANCEL_ON_ABANDON, settings, default=True),
        cancel_on_abandon_set=settings.get(_ENV_CANCEL_ON_ABANDON) is not None,
        session_new_meta=_parse_session_new_meta(settings),
        scrub_output=_env_enabled(_ENV_SCRUB_OUTPUT, settings, default=False),
    )
    return AcpExecutor(
        config=config,
        cwd=cwd,
        os_env=_resolve_os_env(settings),
        extension=extension if extension is not None else generic_acp_extension(),
        on_idle_exit=on_idle_exit if on_idle_exit is not None else _end_this_worker,
        open_shared_process=open_shared_process,
    )


def _end_this_worker() -> None:
    """End this harness process, as a SIGTERM would, so an idle session holds no worker.

    Called when an agent that declared an idle exit (the claude-cloud bridge) has left between
    turns. The runner starts a worker again for the next message.
    """
    # Tell the process manager first: until this process is gone its socket is still open but
    # it refuses new work, so the manager must wait for the exit instead of sending to it.
    marker = os.environ.get("OMNIGENT_HARNESS_ENDING_FILE")
    if marker:
        with contextlib.suppress(OSError):
            Path(marker).touch()
    signal.raise_signal(signal.SIGTERM)


def create_app(
    extension: AcpExtension | None = None,
    *,
    settings: Mapping[str, str] | None = None,
    open_shared_process: OpenAgentProcess | None = None,
    on_idle_exit: Callable[[], None] | None = None,
) -> FastAPI:
    """Build the generic ACP harness's FastAPI app (required entry point).

    The wrapped :class:`AcpExecutor` is constructed lazily on the first turn, so
    a missing command / absent agent binary surfaces as a request-time error
    rather than an app-boot crash.

    :param extension: Vendor behavior for the agent this process drives. A
        vendor's own wrap calls this with its extension (see
        a vendor wrap); the runner calls it with no
        argument for ``harness: acp`` and for a builtin ACP CLI row that declares
        no vendor behavior.
    :param settings: With the two below, passed by a worker that serves several conversations;
        see :func:`_build_acp_executor`.
    :returns: The app the runner serves.
    """
    label = (os.environ if settings is None else settings).get(_ENV_NAME, "").strip()
    adapter = ExecutorAdapter(
        executor_factory=lambda: _build_acp_executor(
            extension,
            settings=settings,
            open_shared_process=open_shared_process,
            on_idle_exit=on_idle_exit,
        ),
        harness_label=label or "ACP agent",
    )
    return adapter.build()
