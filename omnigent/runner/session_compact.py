"""Runner handler for sys_compact: compact the calling session after its turn, then resume it."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import unicodedata
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

from omnigent.claude_paths import claude_account_home_dir
from omnigent.harness_aliases import canonicalize_harness
from omnigent.runner import self_control
from omnigent.tools.builtins.compact import (
    COMPACT_DEFAULT_MODE,
    COMPACT_INSTRUCTIONS_MAX_CHARS,
    COMPACT_MODES,
    COMPACT_RESUME_MAX_CHARS,
)

if TYPE_CHECKING:
    from omnigent.runner.resource_registry import SessionResourceRegistry
    from omnigent.terminals.registry import TerminalRegistry

_logger = logging.getLogger("omnigent.runner.session_compact")

# Harnesses whose runner handles the ``compact`` session event. The runner's event dispatch is
# built from this same set (see ``runner/app.py``), so a tool call and the web UI's /compact
# can never disagree about who supports it.
COMPACT_HARNESSES = frozenset(
    {
        "claude-native",
        "claude-sdk",
        "codex-native",
        "opencode-native",
        "cursor-native",
        "pi-native",
        "hermes-native",
        "qwen-native",
        "devin-native",
    }
)
# Harnesses whose compact command takes a focus argument (``/compact <instructions>``).
COMPACT_INSTRUCTION_HARNESSES = frozenset({"claude-native", "claude-sdk"})
# Harnesses that support fast deterministic tool-output pruning via ``/compact shake`` when the
# ``compact-methods`` plugin is enabled.
COMPACT_SHAKE_HARNESSES = frozenset({"claude-native"})
# Harnesses whose forwarder persists a ``compaction`` item once compaction ends, so the end is
# observable. The others (opencode, devin, qwen) only report a status, so resume waits for quiet.
COMPACTION_ITEM_HARNESSES = frozenset(
    {
        "claude-native",
        "claude-sdk",
        "codex-native",
        "cursor-native",
        "hermes-native",
        "pi-native",
    }
)

# A user message that begins with ``/`` or ``!`` is run as a command by a native terminal.
RESUME_PREFIX = "[sys_compact resume] "
# Tells the session its compaction did not run, so it never takes itself for compacted.
FAILED_PREFIX = "[sys_compact failed] "


@dataclass(frozen=True)
class CompactTiming:
    """How long the resume step waits for compaction to finish.

    :param poll_s: Seconds between checks for the new compaction item.
    :param cap_s: Longest wait for it, e.g. ``300.0``.
    :param fallback_s: For a harness that records no item, the quiet time to wait instead.
    """

    poll_s: float = 2.0
    cap_s: float = 300.0
    fallback_s: float = 60.0


def one_line(text: str) -> str:
    """Collapse whitespace so the text can be typed into a terminal as one line."""
    return " ".join(text.split())


async def _post_event(
    client: httpx.AsyncClient, session_id: str, event: dict[str, Any]
) -> str | None:
    """Post *event* to the session; return ``None`` once accepted, else why it was not."""
    try:
        response = await client.post(f"/v1/sessions/{session_id}/events", json=event, timeout=60.0)
    except httpx.HTTPError as exc:
        _logger.warning("sys_compact %s for %s not delivered: %s", event["type"], session_id, exc)
        return f"the request did not reach the server ({type(exc).__name__})"
    if response.is_error:
        _logger.warning(
            "sys_compact %s for %s refused: %s %s",
            event["type"],
            session_id,
            response.status_code,
            response.text[:300],
        )
        return f"the server refused it: {_error_message(response)}"
    return None


def _error_message(response: httpx.Response) -> str:
    """Return the message of an error response, e.g. ``"Compaction failed: ..."``."""
    try:
        payload = response.json()
    except ValueError:
        payload = None
    error = payload.get("error") if isinstance(payload, dict) else None
    message = error.get("message") if isinstance(error, dict) else None
    if not isinstance(message, str) and isinstance(payload, dict):
        message = payload.get("detail")
    if not isinstance(message, str) or not message.strip():
        message = response.text.strip() or f"HTTP {response.status_code}"
    return one_line(message)[:500]


async def _newest_compaction_id(client: httpx.AsyncClient, session_id: str) -> str | None:
    """Return the id of the session's newest ``compaction`` item, or ``None``."""
    try:
        response = await client.get(
            f"/v1/sessions/{session_id}/items",
            params={"type": "compaction", "order": "desc", "limit": 1},
            timeout=15.0,
        )
        data = response.json().get("data") if response.is_success else None
    except (httpx.HTTPError, ValueError, AttributeError):
        return None
    if isinstance(data, list) and data and isinstance(data[0], dict):
        item_id = data[0].get("id")
        return item_id if isinstance(item_id, str) else None
    return None


async def _wait_for_compaction(
    client: httpx.AsyncClient,
    session_id: str,
    harness: str,
    previous_item_id: str | None,
    timing: CompactTiming,
) -> bool:
    """Wait until compaction looks finished: a new item, else a quiet time, else the cap.

    :returns: ``False`` when the harness records compaction items and none arrived in time.
    """
    loop = asyncio.get_running_loop()
    if harness not in COMPACTION_ITEM_HARNESSES:
        # No observable end on this harness: give the compaction a fixed quiet time, then
        # wait for the session to be idle again, as it is not while a turn or compaction runs.
        await asyncio.sleep(timing.fallback_s)
        outcome = await self_control.wait_for_idle(
            client, session_id, poll_s=timing.poll_s, max_wait_s=timing.cap_s
        )
        if outcome != "idle":
            _logger.warning("sys_compact for %s: session %s after compaction", session_id, outcome)
        return True
    deadline = loop.time() + timing.cap_s
    while loop.time() < deadline:
        await asyncio.sleep(timing.poll_s)
        newest = await _newest_compaction_id(client, session_id)
        # A failed lookup answers None: only a real, different id is the new compaction.
        if newest is not None and newest != previous_item_id:
            return True
    _logger.warning("sys_compact for %s: no new compaction item within the cap", session_id)
    return False


async def _compact_then_resume(
    client: httpx.AsyncClient,
    session_id: str,
    harness: str,
    instructions: str | None,
    resume: str | None,
    timing: CompactTiming,
) -> None:
    # Where the end is observable, it is always watched, so a compaction that never ran is told.
    observable = harness in COMPACTION_ITEM_HARNESSES
    previous_item_id = await _newest_compaction_id(client, session_id) if observable else None
    data: dict[str, Any] = {}
    if instructions is not None:
        data["instructions"] = instructions
    failure = await _post_event(client, session_id, {"type": "compact", "data": data})
    if failure is None and (observable or resume is not None):
        if not await _wait_for_compaction(client, session_id, harness, previous_item_id, timing):
            failure = f"no compaction was recorded within {timing.cap_s:g}s"
    parts = []
    if failure is not None:
        parts.append(f"{FAILED_PREFIX}Your context was not compacted: {failure}.")
    # The work should go on even when compaction failed: the session is no worse off.
    if resume is not None:
        parts.append(RESUME_PREFIX + resume)
    if not parts:
        return
    await _post_event(
        client,
        session_id,
        {
            "type": "message",
            "data": {
                "role": "user",
                "content": [{"type": "input_text", "text": "\n\n".join(parts)}],
            },
        },
    )


def _text_arg(
    args: dict[str, Any], name: str, max_chars: int, *, blank_is_error: bool = False
) -> tuple[str | None, str | None]:
    """Return ``(value, error)`` for an optional text argument.

    A blank value counts as absent, or is an error when *blank_is_error* (``resume``, where a
    blank is more likely a mistake than a choice, and nothing is scheduled for it).
    """
    value = args.get(name)
    if value is None:
        return None, None
    if not isinstance(value, str):
        return None, f"{name} must be a string"
    if len(value) > max_chars:
        return None, f"{name} must be at most {max_chars} characters"
    if not value.strip() and blank_is_error:
        return None, f"{name} must not be blank"
    return (value.strip() or None), None


def _mode_arg(args: dict[str, Any]) -> tuple[str, str | None]:
    """Return ``(mode, error)`` for the optional ``mode`` argument."""
    value = args.get("mode", COMPACT_DEFAULT_MODE)
    if not isinstance(value, str) or value not in COMPACT_MODES:
        allowed = ", ".join(repr(mode) for mode in COMPACT_MODES)
        return COMPACT_DEFAULT_MODE, f"mode must be one of {allowed}"
    return value, None


@dataclass(frozen=True)
class ClaudeCompactContext:
    """Resolved launch context for evaluating Claude Code plugin settings."""

    launch_dir: Path | None = None
    env: Mapping[str, str] | None = None
    invocation_settings: Mapping[str, Any] | None = None
    setting_sources: Collection[str] | None = None
    resolved: bool = True


def _is_compact_methods_plugin_key(key: str) -> bool:
    return key == "compact-methods" or key.startswith("compact-methods@")


def _apply_enabled_plugins(state: dict[str, bool], data: Mapping[str, Any]) -> None:
    """Merge boolean ``enabledPlugins`` entries from *data* into *state*."""
    enabled_plugins = data.get("enabledPlugins")
    if not isinstance(enabled_plugins, Mapping):
        return
    for key, value in enabled_plugins.items():
        if isinstance(key, str) and isinstance(value, bool):
            state[key] = value


def _read_settings_json_strict(path: Path) -> tuple[dict[str, Any] | None, bool]:
    """Read a JSON object settings file, failing closed on unreadable or malformed files."""
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None, True
    except (OSError, UnicodeDecodeError):
        return None, False
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return None, False
    if not isinstance(data, dict) or not all(isinstance(key, str) for key in data):
        return None, False
    return data, True


def _extract_strict_settings_args(
    args: Sequence[str], *, base_dir: Path | None
) -> tuple[dict[str, Any], bool]:
    """Parse all ``--settings`` flags before ``--``, failing closed if any cannot be read."""
    from omnigent.harnesses.claude_native.bridge import _merge_settings_objects

    merged: dict[str, Any] = {}
    index = 0
    end = args.index("--") if "--" in args else len(args)
    while index < end:
        arg = args[index]
        if arg == "--settings":
            if index + 1 >= end:
                return {}, False
            value = args[index + 1]
            index += 2
        elif arg.startswith("--settings="):
            value = arg.partition("=")[2]
            index += 1
        else:
            index += 1
            continue
        text = value.strip()
        if not text:
            return {}, False
        if not text.startswith("{"):
            path = Path(value).expanduser()
            if not path.is_absolute():
                if base_dir is None:
                    return {}, False
                path = base_dir / path
            try:
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                return {}, False
        try:
            payload = json.loads(text)
        except (json.JSONDecodeError, ValueError):
            return {}, False
        if not isinstance(payload, dict):
            return {}, False
        merged = _merge_settings_objects(merged, payload)
    return merged, True


def _claude_spec_settings(agent_spec: object) -> dict[str, Any]:
    """Extract per-agent Claude settings from ``agent_spec.executor.config['settings']``."""
    executor = getattr(agent_spec, "executor", None)
    config = getattr(executor, "config", None)
    if not isinstance(config, Mapping):
        return {}
    value = config.get("settings")
    return dict(value) if isinstance(value, Mapping) else {}


def _find_claude_native_terminal(
    conversation_id: str | None,
    *,
    terminal_registry: TerminalRegistry | None,
    resource_registry: SessionResourceRegistry | None,
) -> Any | None:
    """Return the active ``claude-native`` terminal instance for *conversation_id*, if any."""
    registry = terminal_registry or (
        resource_registry.terminal_registry if resource_registry is not None else None
    )
    if registry is None or not conversation_id:
        return None
    entries = registry.list_for_conversation(conversation_id)
    if not entries:
        return None
    if resource_registry is not None:
        from omnigent.entities.session_resources import terminal_resource_id
        from omnigent.runner.resource_registry import CLAUDE_NATIVE_TERMINAL_ROLE

        for entry in entries:
            terminal_id = terminal_resource_id(entry.terminal_name, entry.session_key)
            if (
                resource_registry.terminal_resource_role(conversation_id, terminal_id)
                == CLAUDE_NATIVE_TERMINAL_ROLE
            ):
                return entry.instance
    fallback = None
    for entry in entries:
        if entry.terminal_name == "claude":
            if entry.session_key == "main":
                return entry.instance
            if fallback is None:
                fallback = entry.instance
    return fallback


def resolve_claude_native_compact_context(
    *,
    conversation_id: str | None = None,
    agent_spec: object = None,
    workspace: Path | None = None,
    terminal_registry: TerminalRegistry | None = None,
    resource_registry: SessionResourceRegistry | None = None,
) -> ClaudeCompactContext:
    """Resolve launch dir, env, and merged invocation settings for a Claude Native session."""
    spec_settings = _claude_spec_settings(agent_spec)
    instance = _find_claude_native_terminal(
        conversation_id,
        terminal_registry=terminal_registry,
        resource_registry=resource_registry,
    )
    if instance is None:
        return ClaudeCompactContext(
            launch_dir=workspace,
            env=None,
            invocation_settings=spec_settings or None,
            setting_sources=None,
            resolved=True,
        )

    from omnigent.harnesses.claude_native.bridge import (
        _claude_setting_sources,
        _merge_settings_objects,
        env_wrapper_hides_launch_cwd,
    )
    from omnigent.host.harness_startup import (
        env_wrapper_chdir,
        env_wrapper_command,
        env_wrapper_environment,
    )
    from omnigent.inner.terminal import terminal_pane_environment

    command = instance.command or ""
    args = list(instance.args)
    pre_wrapper_env = terminal_pane_environment(
        inherit_env=instance.inherit_env,
        env=instance.env,
        env_unset=instance.env_unset,
    )
    wrapper = env_wrapper_environment(command, args, pre_wrapper_env)
    if wrapper is None and Path(command).name == "env":
        return ClaudeCompactContext(resolved=False)
    # Only Claude itself, directly or as the target of a modeled env wrapper,
    # is positively resolved; other wrappers (e.g. sh -c) may change the environment.
    target = (
        env_wrapper_command(command, args, pre_wrapper_env)
        if wrapper is not None
        else (command, args)
    )
    if target is None or Path(target[0]).name != "claude":
        return ClaudeCompactContext(resolved=False)
    launch_env = dict(pre_wrapper_env)
    if wrapper is not None:
        if not wrapper.inherit:
            launch_env = {}
        for key in wrapper.unset:
            launch_env.pop(key, None)
        launch_env.update(wrapper.variables)

    if env_wrapper_hides_launch_cwd(command, args, pre_wrapper_env):
        return ClaudeCompactContext(resolved=False)
    base_cwd: Path | None = Path(instance.launch_cwd) if instance.launch_cwd else workspace
    chdir = env_wrapper_chdir(command, args, pre_wrapper_env)
    if chdir is not None:
        if not chdir or base_cwd is None:
            return ClaudeCompactContext(resolved=False)
        launch_dir: Path | None = (base_cwd / chdir).resolve()
    else:
        launch_dir = base_cwd.resolve() if base_cwd is not None else None

    claude_args = target[1]
    setting_sources = _claude_setting_sources(claude_args)
    args_settings, ok = _extract_strict_settings_args(claude_args, base_dir=launch_dir)
    if not ok:
        return ClaudeCompactContext(resolved=False)
    merged_settings = _merge_settings_objects(spec_settings, args_settings)
    return ClaudeCompactContext(
        launch_dir=launch_dir,
        env=launch_env,
        invocation_settings=merged_settings or None,
        setting_sources=setting_sources,
        resolved=True,
    )


def _resolve_claude_user_settings_path(
    config_dir: Path | None,
    *,
    workspace: Path | None,
    env: Mapping[str, str] | None,
) -> Path | None:
    """Resolve Claude's user settings file using *workspace* for relative config dirs."""
    from omnigent.onboarding.ambient import claude_user_settings_path

    effective_env: Mapping[str, str] = os.environ if env is None else env
    if config_dir is not None:
        if not config_dir.is_absolute() and workspace is None:
            return None
        merged_env = dict(effective_env)
        merged_env["CLAUDE_CONFIG_DIR"] = str(config_dir)
        return claude_user_settings_path(cwd=workspace, env=merged_env)

    configured = effective_env.get("CLAUDE_CONFIG_DIR")
    if configured is not None:
        normalized = unicodedata.normalize("NFC", configured)
        if not os.path.isabs(normalized) and workspace is None:
            return None
    else:
        home_value = effective_env.get("HOME") or str(claude_account_home_dir())
        normalized_home = unicodedata.normalize("NFC", os.path.join(home_value, ".claude"))
        if not os.path.isabs(normalized_home) and workspace is None:
            return None
    return claude_user_settings_path(cwd=workspace, env=effective_env)


def _has_claude_compact_methods_plugin(
    config_dir: Path | None = None,
    *,
    workspace: Path | None = None,
    env: Mapping[str, str] | None = None,
    invocation_settings: Mapping[str, Any] | None = None,
    setting_sources: Collection[str] | None = None,
    managed_settings_paths: Sequence[Path] | None = None,
) -> bool:
    """Return whether Claude Code settings enable the ``compact-methods`` plugin."""
    user_settings_path = _resolve_claude_user_settings_path(
        config_dir, workspace=workspace, env=env
    )
    if user_settings_path is None:
        return False
    resolved_config_dir = user_settings_path.parent

    sources = {"user", "project", "local"} if setting_sources is None else set(setting_sources)
    state: dict[str, bool] = {}

    settings_files: list[Path] = []
    if "user" in sources:
        settings_files.append(user_settings_path)
        settings_files.append(resolved_config_dir / "settings.local.json")
    if workspace is not None:
        if "project" in sources:
            settings_files.append(workspace / ".claude" / "settings.json")
        if "local" in sources:
            settings_files.append(workspace / ".claude" / "settings.local.json")

    for path in settings_files:
        data, ok = _read_settings_json_strict(path)
        if not ok:
            return False
        if data is not None:
            _apply_enabled_plugins(state, data)

    if invocation_settings is not None:
        _apply_enabled_plugins(state, invocation_settings)

    # Managed policy layers outrank user, project, local, and --settings overrides.
    managed_plugins_data, ok = _read_settings_json_strict(
        resolved_config_dir / "plugins" / "managed_plugins.json"
    )
    if not ok:
        return False
    if managed_plugins_data is not None:
        managed_list = managed_plugins_data.get("managed_plugins")
        if isinstance(managed_list, list):
            for key in managed_list:
                if isinstance(key, str) and key:
                    state[key] = True

    if managed_settings_paths is None:
        from omnigent.onboarding.ambient import claude_code_platform_managed_settings_paths

        managed_paths: Sequence[Path] = claude_code_platform_managed_settings_paths()
    else:
        managed_paths = managed_settings_paths

    for managed_path in managed_paths:
        managed_data, ok = _read_settings_json_strict(managed_path)
        if not ok:
            return False
        if managed_data is not None:
            _apply_enabled_plugins(state, managed_data)
        drop_ins = managed_path.with_name("managed-settings.d")
        try:
            names = sorted(
                name
                for name in os.listdir(drop_ins)
                if name.endswith(".json") and not name.startswith(".")
            )
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:
            return False
        for name in names:
            drop_in_data, ok = _read_settings_json_strict(drop_ins / name)
            if not ok:
                return False
            if drop_in_data is not None:
                _apply_enabled_plugins(state, drop_in_data)

    return any(on and _is_compact_methods_plugin_key(key) for key, on in state.items())


async def execute_compact(
    args: dict[str, Any],
    client: httpx.AsyncClient | None,
    session_id: str | None,
    harness: str | None,
    *,
    timing: CompactTiming | None = None,
    poll_s: float = self_control.BOUNDARY_POLL_S,
    workspace: Path | None = None,
    claude_config_dir: Path | None = None,
    claude_env: Mapping[str, str] | None = None,
    claude_invocation_settings: Mapping[str, Any] | None = None,
    claude_setting_sources: Collection[str] | None = None,
    claude_context_resolved: bool = True,
) -> str:
    """Schedule compaction of the calling session for after its turn; return the JSON answer.

    :param args: Tool arguments: optional ``mode``, ``instructions``, and ``resume``.
    :param client: Authenticated server client.
    :param session_id: The calling session.
    :param harness: Canonical harness the session runs, e.g. ``"claude-native"``.
    :param timing: Resume waits; defaults suit real compactions.
    :param poll_s: Spacing of the idle polls, for tests.
    :param workspace: Session launch directory, used for project settings and relative config dirs.
    :param claude_config_dir: Override for Claude Code's user config directory, for tests.
    :param claude_env: Session launch environment, used to read ``CLAUDE_CONFIG_DIR`` and ``HOME``.
    :param claude_invocation_settings: Merged ``--settings`` / per-agent Claude settings.
    :param claude_setting_sources: Explicit ``--setting-sources`` filter, if any.
    :param claude_context_resolved: ``False`` if the native launch context could not be resolved.
    :returns: A JSON string, ``scheduled: true`` or an error.
    """
    mode, mode_error = _mode_arg(args)
    instructions, instructions_error = _text_arg(
        args, "instructions", COMPACT_INSTRUCTIONS_MAX_CHARS
    )
    resume, resume_error = _text_arg(args, "resume", COMPACT_RESUME_MAX_CHARS, blank_is_error=True)
    error = mode_error or instructions_error or resume_error
    if error is None and mode == "shake" and instructions is not None:
        error = (
            "instructions cannot be used with mode='shake'; "
            "omit instructions for shake or use mode='summarize'"
        )
    if error is not None:
        return json.dumps({"error": f"sys_compact: {error}"})
    if client is None or session_id is None:
        return json.dumps({"error": "sys_compact requires an authenticated runner and a session"})
    canonical = canonicalize_harness(harness) if harness else None
    if canonical is None or canonical not in COMPACT_HARNESSES:
        harness_label = canonical or "unknown"
        if mode == "shake":
            error_message = (
                f"sys_compact with mode='shake' is not available: the {harness_label} harness "
                "has no compaction command (including mode='summarize'). Nothing was scheduled."
            )
        else:
            error_message = (
                f"sys_compact is not available: the {harness_label} harness "
                "has no compaction command. Nothing was scheduled."
            )
        return json.dumps(
            {
                "scheduled": False,
                "supported": False,
                "harness": canonical,
                "mode": mode,
                "error": error_message,
            }
        )
    harness_name: str = canonical
    if mode == "shake" and harness_name not in COMPACT_SHAKE_HARNESSES:
        return json.dumps(
            {
                "scheduled": False,
                "supported": False,
                "harness": harness_name,
                "mode": mode,
                "error": (
                    f"sys_compact with mode='shake' is not supported on the {harness_name} "
                    "harness; use mode='summarize' instead. Nothing was scheduled."
                ),
            }
        )
    if mode == "shake" and (
        not claude_context_resolved
        or not _has_claude_compact_methods_plugin(
            config_dir=claude_config_dir,
            workspace=workspace,
            env=claude_env,
            invocation_settings=claude_invocation_settings,
            setting_sources=claude_setting_sources,
        )
    ):
        return json.dumps(
            {
                "scheduled": False,
                "supported": False,
                "harness": harness_name,
                "mode": mode,
                "error": (
                    "sys_compact with mode='shake' requires the 'compact-methods' plugin to be "
                    "enabled in Claude Code settings; enable it or use mode='summarize' instead. "
                    "Nothing was scheduled."
                ),
            }
        )
    if mode == "shake":
        applied = False
        compact_instructions: str | None = "shake"
    else:
        applied = instructions is not None and harness_name in COMPACT_INSTRUCTION_HARNESSES
        compact_instructions = (
            one_line(instructions) if applied and instructions is not None else None
        )
    result = self_control.schedule_after_turn(
        session_id,
        "compact",
        lambda: _compact_then_resume(
            client,
            session_id,
            harness_name,
            compact_instructions,
            resume,
            timing or CompactTiming(),
        ),
        server_client=client,
        poll_s=poll_s,
    )
    return json.dumps(
        {
            "scheduled": True,
            "harness": harness_name,
            "mode": mode,
            "runs": "after_turn",
            "instructions_applied": applied,
            "resume_scheduled": resume is not None,
            "replaced_pending": result.replaced,
        }
    )
