"""A user's burn-rate breaker preferences and how they merge with the server's setting.

The admin's ``burn_rate_circuit_breaker`` config (see :mod:`omnigent.server.burn_rate_config`)
is the baseline. A user may tune their own thresholds and prefer ``audit`` or ``enforce``
for their own sessions, and snooze the breaker on a session after resuming it. Everything
here is pure: the store that persists a :class:`BreakerPreferences` is
:class:`omnigent.stores.user_settings_store.UserSettingsStore`.

With the *ceiling* on (the default for a multi-user server), a user can only tighten what
the admin set: a lower limit, ``enforce`` where the server only audits. With it off (a
personal server) a user can tune or disable their own limits freely.
"""

from __future__ import annotations

import json
import logging
import math
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import Any

from omnigent.server.burn_rate_config import (
    BreakerMode,
    BurnRateSetting,
    ScopeThresholds,
    clean_warn_prompt,
)

logger = logging.getLogger(__name__)

SESSION_SIGNALS = ("usd", "weighted_tokens", "raw_tokens")
USER_SIGNALS = (*SESSION_SIGNALS, "quota_velocity_percent")
SIGNALS_BY_SCOPE: Mapping[str, tuple[str, ...]] = {
    "session": SESSION_SIGNALS,
    "user": USER_SIGNALS,
}
# Most snoozes one user keeps; the soonest to expire are dropped first.
MAX_SNOOZES = 50
# ``"session"`` snoozes a session until it is deleted, bounded so a row cannot live forever.
SESSION_SNOOZE_SECONDS = 7 * 24 * 3600
SNOOZE_DURATIONS: Mapping[str, float] = {
    "30m": 30 * 60,
    "2h": 2 * 3600,
    "session": SESSION_SNOOZE_SECONDS,
}
_OFF_WORDS = frozenset({"off", "none", "disabled"})


class PreferenceError(ValueError):
    """A user's preferences are invalid or loosen what the server's ceiling allows."""


@dataclass(frozen=True)
class BreakerPreferences:
    """One user's saved breaker preferences.

    :param mode: ``audit`` or ``enforce`` for the user's own sessions; ``None`` follows the server.
    :param overrides: Per scope (``session``, ``user``), per signal, the user's limit; ``None``
        turns the signal off. A signal that is absent follows the server.
    :param snoozes: Root session id to the epoch second its snooze ends.
    :param warn_prompt: The user's own warning guidance; ``None`` follows the server's.
    """

    mode: BreakerMode | None = None
    overrides: Mapping[str, Mapping[str, float | None]] = field(default_factory=dict)
    snoozes: Mapping[str, float] = field(default_factory=dict)
    warn_prompt: str | None = None

    @property
    def empty(self) -> bool:
        """Whether nothing is saved (the stored row is then deleted)."""
        return (
            self.mode is None
            and not self.overrides
            and not self.snoozes
            and self.warn_prompt is None
        )

    def active_snoozes(self, now: float) -> dict[str, float]:
        """The snoozes that have not ended yet."""
        return {root: until for root, until in self.snoozes.items() if until > now}

    def with_snooze(self, root: str, until: float, *, now: float) -> BreakerPreferences:
        """These preferences with a snooze on ``root`` ending at ``until``; expired ones go."""
        snoozes = self.active_snoozes(now)
        snoozes[root] = until
        if len(snoozes) > MAX_SNOOZES:
            keep = sorted(snoozes.items(), key=lambda item: item[1], reverse=True)[:MAX_SNOOZES]
            snoozes = dict(keep)
        return replace(self, snoozes=snoozes)

    def without_snooze(self, root: str) -> BreakerPreferences:
        """These preferences without the snooze on ``root``."""
        return replace(self, snoozes={r: u for r, u in self.snoozes.items() if r != root})

    def to_json(self) -> str:
        """The stored form, e.g. ``{"mode":"enforce","overrides":{"session":{"usd":3.0}}}``."""
        data: dict[str, Any] = {}
        if self.mode is not None:
            data["mode"] = self.mode.value
        if self.overrides:
            data["overrides"] = {
                scope: {signal: ("off" if value is None else value) for signal, value in v.items()}
                for scope, v in self.overrides.items()
                if v
            }
        if self.warn_prompt is not None:
            data["warn_prompt"] = self.warn_prompt
        if self.snoozes:
            data["snoozes"] = {root: round(until, 1) for root, until in self.snoozes.items()}
        return json.dumps(data, sort_keys=True, separators=(",", ":"))

    @classmethod
    def from_json(cls, text: str | None) -> BreakerPreferences:
        """Parse a stored value; anything unreadable counts as no preferences."""
        if not text:
            return cls()
        try:
            data = json.loads(text)
            if not isinstance(data, Mapping):
                raise ValueError("not a mapping")
            mode = BreakerMode(data["mode"]) if data.get("mode") else None
            overrides = parse_overrides(data.get("overrides") or {})
            warn_prompt = clean_warn_prompt(data.get("warn_prompt"))
            snoozes = {
                str(root): float(until)
                for root, until in (data.get("snoozes") or {}).items()
                if isinstance(until, int | float) and not isinstance(until, bool)
            }
        except (ValueError, TypeError, KeyError, PreferenceError):
            logger.warning("Ignoring unreadable circuit-breaker preferences")
            return cls()
        return cls(mode=mode, overrides=overrides, snoozes=snoozes, warn_prompt=warn_prompt)


def parse_overrides(raw: Mapping[str, Any]) -> dict[str, dict[str, float | None]]:
    """
    Validate the override section of a request or a stored value.

    A signal maps to a positive number, or to ``"off"`` to disable it; ``None`` drops the
    override so the signal follows the server again.

    :param raw: e.g. ``{"session": {"usd": 3, "raw_tokens": "off"}}``.
    :returns: The overrides as stored, e.g. ``{"session": {"usd": 3.0, "raw_tokens": None}}``.
    :raises PreferenceError: On an unknown scope or signal, or a value that is not positive.
    """
    out: dict[str, dict[str, float | None]] = {}
    for scope, signals in raw.items():
        allowed = SIGNALS_BY_SCOPE.get(scope)
        if allowed is None or not isinstance(signals, Mapping):
            raise PreferenceError(f"unknown scope {scope!r}; use session or user")
        parsed: dict[str, float | None] = {}
        for signal, value in signals.items():
            if signal not in allowed:
                raise PreferenceError(f"{scope}.{signal} is not a tunable signal")
            if value is None:
                continue
            if isinstance(value, str) and value.strip().lower() in _OFF_WORDS:
                parsed[signal] = None
                continue
            if (
                isinstance(value, bool)
                or not isinstance(value, int | float)
                or not math.isfinite(value)
                or value <= 0
            ):
                raise PreferenceError(f"{scope}.{signal} must be a positive number or off")
            parsed[signal] = float(value)
        if parsed:
            out[scope] = parsed
    return out


def ceiling_enforced(setting: BurnRateSetting, *, multi_user: bool) -> bool:
    """Whether users may only tighten the server's limits: the config's choice, else by mode."""
    return multi_user if setting.enforce_ceiling is None else setting.enforce_ceiling


def _limit_on(value: float | None) -> bool:
    return value is not None and value > 0


def _tightened(server: float | None, user: float | None) -> float | None:
    """The user's limit, held to the server's: never above it, never off while it is on."""
    if not _limit_on(server):
        return user
    if user is None or user <= 0:
        return server
    return min(user, server)  # type: ignore[type-var]


def check_ceiling(setting: BurnRateSetting, prefs: BreakerPreferences) -> list[str]:
    """
    What in ``prefs`` loosens the server's setting, one message each.

    :param setting: The server's setting.
    :param prefs: The user's preferences.
    :returns: The violations; empty when the preferences only tighten (or equal) the server's.
    """
    problems: list[str] = []
    if prefs.mode is BreakerMode.AUDIT and setting.mode is BreakerMode.ENFORCE:
        problems.append("mode: audit would loosen the server's enforce mode")
    for scope, signals in prefs.overrides.items():
        server = getattr(setting, scope)
        for signal, value in signals.items():
            base = getattr(server, signal)
            if _tightened(base, value) != value:
                shown = "off" if value is None else f"{value:g}"
                limit = "off" if base is None else f"{base:g}"
                problems.append(
                    f"{scope}.{signal}: {shown} is looser than the server limit {limit}"
                )
    return problems


def validate_preferences(
    setting: BurnRateSetting, prefs: BreakerPreferences, *, ceiling: bool
) -> BreakerPreferences:
    """
    Check ``prefs`` against the ceiling.

    :raises PreferenceError: When the ceiling is on and the preferences loosen the server's.
    """
    if ceiling:
        problems = check_ceiling(setting, prefs)
        if problems:
            raise PreferenceError("; ".join(problems))
    return prefs


@dataclass(frozen=True)
class EffectiveBreaker:
    """What applies to one user's sessions: the server's setting merged with their preferences."""

    mode: BreakerMode
    session: ScopeThresholds
    user: ScopeThresholds
    ceiling: bool
    warn_prompt: str | None = None


def resolve_effective(
    setting: BurnRateSetting, prefs: BreakerPreferences, *, ceiling: bool
) -> EffectiveBreaker:
    """
    Merge the server's setting with a user's preferences.

    With the ceiling on, a looser preference is clamped to the server's level here too, so a
    server that tightens its limits later applies them to a user who saved looser ones.

    :param setting: The server's setting.
    :param prefs: The user's preferences.
    :param ceiling: Whether users may only tighten the server's limits.
    """
    mode = prefs.mode or setting.mode
    if ceiling and setting.mode is BreakerMode.ENFORCE:
        mode = BreakerMode.ENFORCE
    return EffectiveBreaker(
        mode=mode,
        session=_merge(setting.session, prefs.overrides.get("session", {}), ceiling, setting),
        user=_merge(setting.user, prefs.overrides.get("user", {}), ceiling, setting),
        ceiling=ceiling,
        warn_prompt=prefs.warn_prompt or setting.warn_prompt,
    )


def _merge(
    base: ScopeThresholds,
    overrides: Mapping[str, float | None],
    ceiling: bool,
    setting: BurnRateSetting,
) -> ScopeThresholds:
    values: dict[str, float | None] = {}
    for signal in USER_SIGNALS:
        server = getattr(base, signal)
        if signal in overrides:
            user = overrides[signal]
            values[signal] = _tightened(server, user) if ceiling else user
        else:
            values[signal] = server
    warn = base.quota_velocity_warn_percent
    quota = values["quota_velocity_percent"]
    if warn is not None and _limit_on(quota) and quota != base.quota_velocity_percent:
        # Keep the early warning below a tightened limit, or it could never fire.
        warn = min(warn, quota * setting.warn_ratio)  # type: ignore[operator]
    return ScopeThresholds(
        usd=values["usd"],
        weighted_tokens=values["weighted_tokens"],
        raw_tokens=values["raw_tokens"],
        quota_velocity_percent=values["quota_velocity_percent"],
        quota_velocity_warn_percent=warn,
    )


def thresholds_json(thresholds: ScopeThresholds, scope: str) -> dict[str, float | None]:
    """A scope's limits for the settings API; ``None`` means the signal is off."""
    return {
        signal: (value if _limit_on(value) else None)
        for signal in SIGNALS_BY_SCOPE[scope]
        for value in (getattr(thresholds, signal),)
    }
