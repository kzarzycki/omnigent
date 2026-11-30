"""Central auto-compaction token cap parsing, propagation, and harness helpers.

Deployments configure an optional positive integer token cap
(``autocompact_tokens`` in server config or ``OMNIGENT_AUTOCOMPACT_TOKENS`` in
the environment) without hardcoding any default cap in source. When unset,
every harness retains its own built-in compaction threshold.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import httpx

_logger = logging.getLogger(__name__)

AUTOCOMPACT_TOKENS_CONFIG_KEY = "autocompact_tokens"
AUTOCOMPACT_TOKENS_ENV_VAR = "OMNIGENT_AUTOCOMPACT_TOKENS"
RUNNER_AUTOCOMPACT_TOKENS_ENV_VAR = "OMNIGENT_RUNNER_AUTOCOMPACT_TOKENS"

CLAUDE_AUTOCOMPACT_PCT_ENV_VAR = "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE"
CLAUDE_AUTOCOMPACT_MIN_PCT = 1
CLAUDE_AUTOCOMPACT_MAX_PCT = 100
DEFAULT_CLAUDE_CONTEXT_WINDOW = 200_000
_CLAUDE_1M_SUFFIX = "[1m]"
_CLAUDE_1M_CONTEXT_WINDOW = 1_000_000
_CLAUDE_FAMILY_ENV_VARS: Mapping[str, str] = {
    "fable": "ANTHROPIC_DEFAULT_FABLE_MODEL",
    "opus": "ANTHROPIC_DEFAULT_OPUS_MODEL",
    "sonnet": "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "haiku": "ANTHROPIC_DEFAULT_HAIKU_MODEL",
}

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
    3. Per-session server value from ``RunnerSessionInitEnvelope``.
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


def resolve_claude_context_window(
    model: str | None,
    *,
    spec_context_window: int | None = None,
    model_override: str | None = None,
    env: Mapping[str, str] | None = None,
) -> int:
    """Resolve the effective context window in tokens for a Claude model.

    Handles spec-declared windows, Anthropic ``[1m]`` suffixes (including family
    aliases such as ``opus[1m]``), pinned ``ANTHROPIC_DEFAULT_<FAMILY>_MODEL``
    mappings, and the shared model catalog, falling back to
    :data:`DEFAULT_CLAUDE_CONTEXT_WINDOW` (200K) when unknown.
    """
    if (
        spec_context_window is not None
        and not isinstance(spec_context_window, bool)
        and spec_context_window > 0
        and model_override is None
    ):
        return spec_context_window

    lookup_env = env or {}
    effective_model = model_override if model_override is not None else model
    if not effective_model:
        effective_model = lookup_env.get("ANTHROPIC_MODEL") or os.environ.get("ANTHROPIC_MODEL")

    if isinstance(effective_model, str) and effective_model.strip():
        cleaned = effective_model.strip()
        bare = cleaned.rsplit("/", 1)[-1].split(":", 1)[0].strip().lower()
        if bare.endswith(_CLAUDE_1M_SUFFIX):
            return _CLAUDE_1M_CONTEXT_WINDOW

        family_env = _CLAUDE_FAMILY_ENV_VARS.get(bare)
        if family_env is not None:
            pinned = lookup_env.get(family_env) or os.environ.get(family_env)
            if isinstance(pinned, str) and pinned.strip():
                cleaned = pinned.strip()
                if cleaned.lower().endswith(_CLAUDE_1M_SUFFIX):
                    return _CLAUDE_1M_CONTEXT_WINDOW

        from omnigent.llms.context_window import find_model_context_window

        found = find_model_context_window(cleaned)
        if found is not None and found > 0:
            return found

    return DEFAULT_CLAUDE_CONTEXT_WINDOW


def claude_autocompact_pct(autocompact_tokens: int, context_window: int) -> int:
    """Translate a token cap into Claude Code's integer percentage override.

    Clamps the result to [:data:`CLAUDE_AUTOCOMPACT_MIN_PCT`,
    :data:`CLAUDE_AUTOCOMPACT_MAX_PCT`] (``1``..``100``).

    :param autocompact_tokens: Positive token cap.
    :param context_window: Positive model context window in tokens.
    :returns: Clamped integer percentage in ``[1, 100]``.
    :raises ValueError: When either argument is non-positive.
    """
    if isinstance(autocompact_tokens, bool) or autocompact_tokens <= 0:
        raise ValueError(f"autocompact_tokens must be positive, got {autocompact_tokens!r}")
    if isinstance(context_window, bool) or context_window <= 0:
        raise ValueError(f"context_window must be positive, got {context_window!r}")
    raw_pct = round((autocompact_tokens * 100) / context_window)
    return max(CLAUDE_AUTOCOMPACT_MIN_PCT, min(CLAUDE_AUTOCOMPACT_MAX_PCT, raw_pct))


def claude_autocompact_env_override(
    *,
    autocompact_tokens: int | None,
    model: str | None = None,
    spec_context_window: int | None = None,
    model_override: str | None = None,
    target_env: Mapping[str, str] | None = None,
    ambient_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Compute ``{CLAUDE_AUTOCOMPACT_PCT_OVERRIDE: "<pct>"}`` when applicable.

    Returns ``{}`` when *autocompact_tokens* is unset/invalid or when the user
    already explicitly set ``CLAUDE_AUTOCOMPACT_PCT_OVERRIDE`` in *target_env*
    or *ambient_env*.
    """
    parsed = parse_autocompact_tokens(autocompact_tokens, source="claude autocompact_tokens")
    if parsed is None:
        return {}
    if target_env is not None and (target_env.get(CLAUDE_AUTOCOMPACT_PCT_ENV_VAR) or "").strip():
        return {}
    source_ambient = os.environ if ambient_env is None else ambient_env
    if (source_ambient.get(CLAUDE_AUTOCOMPACT_PCT_ENV_VAR) or "").strip():
        return {}
    context_window = resolve_claude_context_window(
        model,
        spec_context_window=spec_context_window,
        model_override=model_override,
        env=target_env,
    )
    return {CLAUDE_AUTOCOMPACT_PCT_ENV_VAR: str(claude_autocompact_pct(parsed, context_window))}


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
