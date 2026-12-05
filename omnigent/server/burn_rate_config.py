"""The server's burn-rate circuit breaker setting.

An admin sets ``burn_rate_circuit_breaker`` in the server config YAML (see
:mod:`omnigent.server.server_config`). It is opt-in twice over: the
``burn_rate_circuit_breaker`` release feature must be enabled and ``mode`` must be
``audit`` or ``enforce``. Every threshold below is an initial starting point meant to be
calibrated in ``audit`` mode on a live deployment.

.. code-block:: yaml

    burn_rate_circuit_breaker:
      mode: audit               # off | audit | enforce
      window: 10m
      warn_ratio: 0.7
      escalation_grace_seconds: 30
      settle_seconds: 5
      fence_ttl_seconds: 3600   # a fence lifts itself after this long
      weights: {cache_read: 0.1, cache_write: 1.25}
      session: {usd: 5, weighted_tokens: 1500000, raw_tokens: 15000000,
                retry_loop: {identical_calls: 8, consecutive_errors: 10, window: 2m}}
      user: {usd: 25, weighted_tokens: 5000000, raw_tokens: 50000000,
             quota_velocity_percent: 25, quota_velocity_warn_percent: 15}
      warn_prompt: null         # optional: replaces the built-in token-efficiency guidance
      exclude: {users: [], projects: [], labels: ["omni.role=verifier"]}
      enforce_ceiling: true     # users may only tighten these limits (default: multi-user only)
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from omnigent.server.server_config import config_str_list, load_server_config

logger = logging.getLogger(__name__)

BURN_RATE_KEY = "burn_rate_circuit_breaker"
# Retention of the in-memory ring buffer is never longer than this, however a window is set.
MAX_WINDOW_SECONDS = 60 * 60
# Longest custom warning prompt accepted, so one cannot flood a session's context.
MAX_WARN_PROMPT_CHARS = 1000

_DURATION_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([smh]?)\s*$")
_DURATION_UNITS = {"": 1, "s": 1, "m": 60, "h": 3600}


class BreakerMode(StrEnum):
    """What the breaker does when a signal trips."""

    OFF = "off"
    AUDIT = "audit"
    ENFORCE = "enforce"


@dataclass(frozen=True)
class TokenWeights:
    """Weights of the cache-weighted token signal."""

    cache_read: float = 0.1
    cache_write: float = 1.25


@dataclass(frozen=True)
class ScopeThresholds:
    """Trip levels of one scope; ``None`` turns a signal off for it."""

    usd: float | None
    weighted_tokens: float | None
    raw_tokens: float | None
    quota_velocity_percent: float | None = None
    quota_velocity_warn_percent: float | None = None


@dataclass(frozen=True)
class RetryLoopThresholds:
    """Tight retry-loop heuristic: identical calls or consecutive errors in a short window."""

    identical_calls: int = 8
    consecutive_errors: int = 10
    window_seconds: float = 120.0


@dataclass(frozen=True)
class BurnRateSetting:
    """The admin's setting, parsed from the server config."""

    mode: BreakerMode = BreakerMode.OFF
    window_seconds: float = 600.0
    warn_ratio: float = 0.7
    escalation_grace_seconds: float = 30.0
    settle_seconds: float = 5.0
    fence_ttl_seconds: float = 3600.0
    weights: TokenWeights = field(default_factory=TokenWeights)
    session: ScopeThresholds = field(
        default_factory=lambda: ScopeThresholds(
            usd=5.0, weighted_tokens=1_500_000.0, raw_tokens=15_000_000.0
        )
    )
    user: ScopeThresholds = field(
        default_factory=lambda: ScopeThresholds(
            usd=25.0,
            weighted_tokens=5_000_000.0,
            raw_tokens=50_000_000.0,
            quota_velocity_percent=25.0,
            quota_velocity_warn_percent=15.0,
        )
    )
    retry: RetryLoopThresholds = field(default_factory=RetryLoopThresholds)
    exclude_users: frozenset[str] = frozenset()
    exclude_projects: frozenset[str] = frozenset()
    exclude_labels: frozenset[tuple[str, str]] = frozenset()
    # ``None`` lets the server decide: on for a multi-user deployment, off for a personal one.
    enforce_ceiling: bool | None = None
    # Replaces the built-in token-efficiency guidance in the in-band warning; ``None`` keeps it.
    warn_prompt: str | None = None

    @property
    def active(self) -> bool:
        """Whether the breaker evaluates anything."""
        return self.mode is not BreakerMode.OFF


def parse_duration_seconds(value: Any, default: float, *, name: str) -> float:
    """
    Parse a positive duration: a number of seconds or text such as ``"10m"``, ``"30s"``.

    :param value: The raw YAML value; ``None`` keeps *default*.
    :param default: Seconds used when *value* is absent or invalid.
    :param name: Setting name for the warning on an invalid value.
    :returns: The duration in seconds.
    """
    if value is None:
        return default
    if isinstance(value, bool):
        logger.warning("%s.%s is not a duration; using %ss", BURN_RATE_KEY, name, default)
        return default
    if isinstance(value, (int, float)):
        seconds = float(value)
    else:
        match = _DURATION_RE.match(str(value))
        seconds = float(match.group(1)) * _DURATION_UNITS[match.group(2)] if match else -1.0
    if seconds <= 0:
        logger.warning("%s.%s is not a positive duration; using %ss", BURN_RATE_KEY, name, default)
        return default
    return seconds


def _number(
    value: Any, default: float | None, *, name: str, allow_none: bool = True
) -> float | None:
    """A non-negative number, ``default`` when absent, ``None`` when set to ``null``/``off``."""
    if value is None:
        return default
    if isinstance(value, str) and value.strip().lower() in {"off", "none", "null"} and allow_none:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        logger.warning(
            "%s.%s is not a non-negative number; using %s", BURN_RATE_KEY, name, default
        )
        return default
    return float(value)


def _count(value: Any, default: int, *, name: str) -> int:
    """A positive integer, falling back to *default* with a warning."""
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        logger.warning("%s.%s is not a positive integer; using %s", BURN_RATE_KEY, name, default)
        return default
    return value


def _optional_bool(value: Any, *, name: str) -> bool | None:
    """A boolean, or ``None`` (decide per deployment) when absent or not a boolean."""
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    logger.warning("%s.%s must be true or false; deciding per deployment", BURN_RATE_KEY, name)
    return None


def clean_warn_prompt(value: Any) -> str | None:
    """
    Normalize a custom warning prompt: stripped text, or ``None`` for the built-in default.

    :param value: A string, or ``None``.
    :returns: The stripped prompt; ``None`` when absent or blank.
    :raises ValueError: When *value* is not text or is longer than :data:`MAX_WARN_PROMPT_CHARS`.
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("warn_prompt must be text")
    text = value.strip()
    if len(text) > MAX_WARN_PROMPT_CHARS:
        raise ValueError(f"warn_prompt must be at most {MAX_WARN_PROMPT_CHARS} characters")
    return text or None


def _yaml_warn_prompt(value: Any) -> str | None:
    """The config's ``warn_prompt``; an invalid one logs a warning and keeps the default."""
    try:
        return clean_warn_prompt(value)
    except ValueError as exc:
        logger.warning("%s.%s; using the built-in prompt", BURN_RATE_KEY, exc)
        return None


def _section(raw: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    """A mapping section, empty when absent or malformed."""
    value = raw.get(key)
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        logger.warning("%s.%s must be a mapping; using defaults", BURN_RATE_KEY, key)
        return {}
    return value


def _thresholds(raw: Mapping[str, Any], base: ScopeThresholds, scope: str) -> ScopeThresholds:
    """Override *base* with the keys present in the YAML section *raw*."""
    return ScopeThresholds(
        usd=_number(raw.get("usd"), base.usd, name=f"{scope}.usd"),
        weighted_tokens=_number(
            raw.get("weighted_tokens"), base.weighted_tokens, name=f"{scope}.weighted_tokens"
        ),
        raw_tokens=_number(raw.get("raw_tokens"), base.raw_tokens, name=f"{scope}.raw_tokens"),
        quota_velocity_percent=_number(
            raw.get("quota_velocity_percent"),
            base.quota_velocity_percent,
            name=f"{scope}.quota_velocity_percent",
        ),
        quota_velocity_warn_percent=_number(
            raw.get("quota_velocity_warn_percent"),
            base.quota_velocity_warn_percent,
            name=f"{scope}.quota_velocity_warn_percent",
        ),
    )


def burn_rate_setting(config: Mapping[str, Any] | None = None) -> BurnRateSetting:
    """
    Return the server's burn-rate breaker setting; ``mode: off`` when unset or invalid.

    An invalid section or mode logs a warning and counts as off, so a typo never
    turns enforcement on.

    :param config: Loaded server config; ``None`` reads it now.
    :returns: The parsed setting.
    """
    raw = (load_server_config() if config is None else config).get(BURN_RATE_KEY)
    if raw is None:
        return BurnRateSetting()
    if not isinstance(raw, Mapping):
        logger.warning("server config %s must be a mapping; the breaker stays off", BURN_RATE_KEY)
        return BurnRateSetting()
    try:
        mode = BreakerMode(str(raw.get("mode", "off")).strip().lower())
    except ValueError:
        logger.warning(
            "server config %s.mode must be off, audit or enforce; the breaker stays off",
            BURN_RATE_KEY,
        )
        return BurnRateSetting()
    defaults = BurnRateSetting()
    window = min(
        parse_duration_seconds(raw.get("window"), defaults.window_seconds, name="window"),
        MAX_WINDOW_SECONDS,
    )
    warn_ratio = _number(raw.get("warn_ratio"), defaults.warn_ratio, name="warn_ratio")
    if warn_ratio is None or not 0 < warn_ratio <= 1:
        logger.warning("%s.warn_ratio must be in (0, 1]; using %s", BURN_RATE_KEY, 0.7)
        warn_ratio = defaults.warn_ratio
    grace = parse_duration_seconds(
        raw.get("escalation_grace_seconds"),
        defaults.escalation_grace_seconds,
        name="escalation_grace_seconds",
    )
    settle = parse_duration_seconds(
        raw.get("settle_seconds"), defaults.settle_seconds, name="settle_seconds"
    )
    weights_raw = _section(raw, "weights")
    weights = TokenWeights(
        cache_read=_number(
            weights_raw.get("cache_read"), defaults.weights.cache_read, name="weights.cache_read"
        )
        or 0.0,
        cache_write=_number(
            weights_raw.get("cache_write"),
            defaults.weights.cache_write,
            name="weights.cache_write",
        )
        or 0.0,
    )
    session_raw = _section(raw, "session")
    retry_raw = _section(session_raw, "retry_loop")
    retry = RetryLoopThresholds(
        identical_calls=_count(
            retry_raw.get("identical_calls"),
            defaults.retry.identical_calls,
            name="session.retry_loop.identical_calls",
        ),
        consecutive_errors=_count(
            retry_raw.get("consecutive_errors"),
            defaults.retry.consecutive_errors,
            name="session.retry_loop.consecutive_errors",
        ),
        window_seconds=parse_duration_seconds(
            retry_raw.get("window"),
            defaults.retry.window_seconds,
            name="session.retry_loop.window",
        ),
    )
    exclude = _section(raw, "exclude")
    labels: set[tuple[str, str]] = set()
    for item in config_str_list(exclude.get("labels")):
        key, sep, value = item.partition("=")
        if sep:
            labels.add((key.strip(), value.strip()))
        else:
            logger.warning("%s label exclusion %r is not key=value", BURN_RATE_KEY, item)
    return BurnRateSetting(
        mode=mode,
        window_seconds=window,
        warn_ratio=warn_ratio,
        escalation_grace_seconds=max(grace, settle),
        settle_seconds=settle,
        fence_ttl_seconds=parse_duration_seconds(
            raw.get("fence_ttl_seconds"), defaults.fence_ttl_seconds, name="fence_ttl_seconds"
        ),
        weights=weights,
        session=_thresholds(session_raw, defaults.session, "session"),
        user=_thresholds(_section(raw, "user"), defaults.user, "user"),
        retry=retry,
        exclude_users=frozenset(config_str_list(exclude.get("users"))),
        exclude_projects=frozenset(config_str_list(exclude.get("projects"))),
        exclude_labels=frozenset(labels),
        enforce_ceiling=_optional_bool(raw.get("enforce_ceiling"), name="enforce_ceiling"),
        warn_prompt=_yaml_warn_prompt(raw.get("warn_prompt")),
    )
