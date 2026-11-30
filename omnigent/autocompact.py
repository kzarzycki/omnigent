"""Central auto-compaction token cap parsing, propagation, and harness helpers.

Deployments configure an optional positive integer token cap
(``autocompact_tokens`` in server config or ``OMNIGENT_AUTOCOMPACT_TOKENS`` in
the environment) without hardcoding any default cap in source. When unset,
every harness retains its own built-in compaction threshold.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import httpx

_logger = logging.getLogger(__name__)

AUTOCOMPACT_TOKENS_CONFIG_KEY = "autocompact_tokens"
AUTOCOMPACT_TOKENS_ENV_VAR = "OMNIGENT_AUTOCOMPACT_TOKENS"
RUNNER_AUTOCOMPACT_TOKENS_ENV_VAR = "OMNIGENT_RUNNER_AUTOCOMPACT_TOKENS"

CLAUDE_AUTOCOMPACT_WINDOW_ENV_VAR = "CLAUDE_CODE_AUTO_COMPACT_WINDOW"
CLAUDE_AUTOCOMPACT_ARG = "--autocompact"
CLAUDE_SETTINGS_AUTOCOMPACT_KEY = "autoCompactWindow"

CODEX_AUTOCOMPACT_TOKEN_LIMIT_KEY = "model_auto_compact_token_limit"
AGY_AUTOCOMPACT_ENV_VAR = "AGY_CLI_AUTO_COMPACT_OVERRIDE"

# Per-session server setting delivered via RunnerSessionInitEnvelope.
_session_autocompact_tokens: dict[str, int | None] = {}


def parse_autocompact_tokens(raw: object, *, source: str) -> int | None:
    """Validate an ``autocompact_tokens`` value as a positive integer or ``None``.

    Malformed, boolean, or non-positive values log a warning and degrade to
    ``None`` (unset) so an operator typo never prevents startup or launches.

    :param raw: Candidate token limit from YAML, env, JSON, or a frame.
    :param source: Human-readable origin for warning logs.
    :returns: Positive integer token cap, or ``None`` when unset or invalid.
    """
    if raw is None:
        return None
    if isinstance(raw, bool):
        _logger.warning("%s must be a positive integer, got bool %r — ignoring", source, raw)
        return None
    value: int
    if isinstance(raw, int):
        value = raw
    elif isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return None
        try:
            value = int(stripped)
        except ValueError:
            _logger.warning("%s must be a positive integer, got %r — ignoring", source, raw)
            return None
    else:
        _logger.warning("%s must be a positive integer, got %r — ignoring", source, raw)
        return None
    if value <= 0:
        _logger.warning("%s must be positive, got %d — ignoring", source, value)
        return None
    return value


def set_session_autocompact_tokens(session_id: str, tokens: object) -> None:
    """Record the server's ``autocompact_tokens`` value for *session_id*.

    :param session_id: Session served by this runner.
    :param tokens: Positive integer cap from session-init, or ``None`` when unset.
    """
    parsed = parse_autocompact_tokens(
        tokens, source=f"session_init[{session_id}].autocompact_tokens"
    )
    _session_autocompact_tokens[session_id] = parsed


def session_autocompact_tokens(session_id: str | None) -> int | None:
    """Return the recorded session-init cap for *session_id*, or ``None``."""
    if not session_id:
        return None
    return _session_autocompact_tokens.get(session_id)


def clear_session_autocompact_tokens(session_id: str | None = None) -> None:
    """Forget recorded per-session caps (one session or all)."""
    if session_id is None:
        _session_autocompact_tokens.clear()
    else:
        _session_autocompact_tokens.pop(session_id, None)


def agent_spec_autocompact_tokens(agent_spec: object | None) -> int | None:
    """Extract optional ``compaction.autocompact_tokens`` from an agent spec.

    Accepts either an ``AgentSpec`` or a ``ResolvedSpec`` wrapper without
    importing the spec graph eagerly.

    :param agent_spec: Agent spec, resolved wrapper, or ``None``.
    :returns: Positive integer override, or ``None`` when absent.
    """
    if agent_spec is None:
        return None
    spec = getattr(agent_spec, "spec", agent_spec)
    compaction = getattr(spec, "compaction", None)
    if compaction is None:
        return None
    return parse_autocompact_tokens(
        getattr(compaction, "autocompact_tokens", None),
        source="agent_spec.compaction.autocompact_tokens",
    )


def resolve_effective_autocompact_tokens(
    *,
    session_id: str | None = None,
    agent_spec: object | None = None,
    explicit: int | None = None,
    env: Mapping[str, str] | None = None,
) -> int | None:
    """Resolve the active ``autocompact_tokens`` cap in precedence order.

    Precedence:
    1. Explicit caller-provided value.
    2. Per-agent override (``agent_spec.compaction.autocompact_tokens``).
    3. Per-session server value from ``RunnerSessionInitEnvelope`` (the
       session's role value when its ``omni.role`` label has one, else the
       central value).
    4. Host-stamped runner env (:data:`RUNNER_AUTOCOMPACT_TOKENS_ENV_VAR`).
    5. Standalone/CLI env (:data:`AUTOCOMPACT_TOKENS_ENV_VAR`).
    6. ``None`` (leave harness defaults untouched).
    """
    if explicit is not None:
        return parse_autocompact_tokens(explicit, source="explicit autocompact_tokens")
    spec_tokens = agent_spec_autocompact_tokens(agent_spec)
    if spec_tokens is not None:
        return spec_tokens
    if session_id and session_id in _session_autocompact_tokens:
        session_value = _session_autocompact_tokens[session_id]
        if session_value is not None:
            return session_value
    source = os.environ if env is None else env
    runner_raw = source.get(RUNNER_AUTOCOMPACT_TOKENS_ENV_VAR)
    if runner_raw is not None and runner_raw.strip():
        return parse_autocompact_tokens(runner_raw, source=RUNNER_AUTOCOMPACT_TOKENS_ENV_VAR)
    ambient_raw = source.get(AUTOCOMPACT_TOKENS_ENV_VAR)
    if ambient_raw is not None and ambient_raw.strip():
        return parse_autocompact_tokens(ambient_raw, source=AUTOCOMPACT_TOKENS_ENV_VAR)
    return None


def claude_launch_autocompact_window(
    launch_args: Sequence[str] | None = None,
    *,
    cwd: str | os.PathLike[str] | None = None,
    home: str | os.PathLike[str] | None = None,
) -> bool:
    """Whether a Claude launch already carries its own compaction window.

    True for an ``--autocompact`` argument (``--autocompact 150k`` or
    ``--autocompact=150k``) or an ``autoCompactWindow`` key in the user,
    project, or local Claude Code settings files.

    :param launch_args: Claude CLI arguments, e.g. ``["--autocompact", "150k"]``.
    :param cwd: Project directory whose ``.claude/settings*.json`` Claude reads.
    :param home: Home directory holding ``.claude/settings.json``; defaults to the user's.
    """
    for arg in launch_args or ():
        if arg == CLAUDE_AUTOCOMPACT_ARG or arg.startswith(CLAUDE_AUTOCOMPACT_ARG + "="):
            return True
    base_home = Path(home) if home is not None else Path.home()
    paths = [base_home / ".claude" / "settings.json"]
    if cwd is not None:
        paths += [
            Path(cwd) / ".claude" / "settings.json",
            Path(cwd) / ".claude" / "settings.local.json",
        ]
    for path in paths:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and data.get(CLAUDE_SETTINGS_AUTOCOMPACT_KEY) is not None:
            return True
    return False


def claude_autocompact_env_override(
    *,
    autocompact_tokens: int | None,
    launch_args: Sequence[str] | None = None,
    cwd: str | os.PathLike[str] | None = None,
    home: str | os.PathLike[str] | None = None,
    target_env: Mapping[str, str] | None = None,
    ambient_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Compute ``{CLAUDE_CODE_AUTO_COMPACT_WINDOW: "<tokens>"}`` when applicable.

    The cap goes to Claude Code in tokens, so no context window is guessed.
    Returns ``{}`` when *autocompact_tokens* is unset or invalid, or when the
    launch carries its own window (``--autocompact``, a settings
    ``autoCompactWindow``, or ``CLAUDE_CODE_AUTO_COMPACT_WINDOW`` in
    *target_env* or *ambient_env*): the env variable would outrank it. A value
    under Claude Code's 100k minimum is passed as is; Claude Code clamps it.
    """
    parsed = parse_autocompact_tokens(autocompact_tokens, source="claude autocompact_tokens")
    if parsed is None:
        return {}
    if (
        target_env is not None
        and (target_env.get(CLAUDE_AUTOCOMPACT_WINDOW_ENV_VAR) or "").strip()
    ):
        return {}
    source_ambient = os.environ if ambient_env is None else ambient_env
    if (source_ambient.get(CLAUDE_AUTOCOMPACT_WINDOW_ENV_VAR) or "").strip():
        return {}
    if claude_launch_autocompact_window(launch_args, cwd=cwd, home=home):
        return {}
    return {CLAUDE_AUTOCOMPACT_WINDOW_ENV_VAR: str(parsed)}


def agy_autocompact_env_override(
    *,
    autocompact_tokens: int | None,
    target_env: Mapping[str, str] | None = None,
    ambient_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Compute ``{AGY_CLI_AUTO_COMPACT_OVERRIDE: "<tokens>"}`` when applicable.

    Returns ``{}`` when *autocompact_tokens* is unset/invalid or when the user
    already explicitly set ``AGY_CLI_AUTO_COMPACT_OVERRIDE`` in *target_env*
    or *ambient_env*.
    """
    parsed = parse_autocompact_tokens(autocompact_tokens, source="antigravity autocompact_tokens")
    if parsed is None:
        return {}
    if target_env is not None and (target_env.get(AGY_AUTOCOMPACT_ENV_VAR) or "").strip():
        return {}
    source_ambient = os.environ if ambient_env is None else ambient_env
    if (source_ambient.get(AGY_AUTOCOMPACT_ENV_VAR) or "").strip():
        return {}
    return {AGY_AUTOCOMPACT_ENV_VAR: str(parsed)}


async def fetch_server_autocompact_tokens(client: httpx.AsyncClient) -> int | None:
    """Best-effort read of ``autocompact_tokens`` from ``GET /v1/info``."""
    try:
        response = await client.get("/v1/info", timeout=5.0)
        if response.status_code != 200:
            return None
        payload = response.json()
    except Exception:  # noqa: BLE001 - best-effort lookup must never break startup
        return None
    if not isinstance(payload, dict):
        return None
    return parse_autocompact_tokens(
        payload.get(AUTOCOMPACT_TOKENS_CONFIG_KEY),
        source="GET /v1/info autocompact_tokens",
    )
