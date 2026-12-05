"""Admin overrides of the server's burn-rate breaker setting, applied live.

The server config YAML (see :mod:`omnigent.server.burn_rate_config`) is the baseline. An admin
may layer an override on it from Settings > Admin: the mode, the rolling window, the ceiling
choice and the session and user limits. The override is stored in the database, so it outlives a
restart, and :class:`CircuitBreakerAdmin` applies it to the running breaker at once. Deleting the
override returns every value to the YAML.

Only what the admin saved is stored: a signal left out follows the YAML, a signal set to
``null`` is switched off.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

from omnigent.server.burn_rate_config import (
    MAX_WINDOW_SECONDS,
    BreakerMode,
    BurnRateSetting,
    ScopeThresholds,
    clean_warn_prompt,
)
from omnigent.server.circuit_breaker_preferences import (
    SIGNALS_BY_SCOPE,
    ceiling_enforced,
    thresholds_json,
)

if TYPE_CHECKING:
    from fastapi import FastAPI

    from omnigent.server.circuit_breaker import CircuitBreaker

logger = logging.getLogger(__name__)

# The shortest rolling window an admin may set; the longest is :data:`MAX_WINDOW_SECONDS`.
MIN_WINDOW_SECONDS = 60.0
_SCOPES = ("session", "user")


class AdminOverrideError(ValueError):
    """An admin override is not valid."""


@dataclass(frozen=True)
class AdminOverride:
    """What an admin saved over the YAML setting.

    :param mode: The server-wide mode.
    :param window_seconds: The rolling window; ``None`` follows the YAML.
    :param enforce_ceiling: Whether users may only tighten limits; ``None`` follows the YAML
        (and then the deployment: on for a multi-user server).
    :param session: Per session signal, a limit, or ``None`` to switch the signal off. A signal
        that is absent follows the YAML.
    :param user: The same for the user signals.
    :param warn_prompt: Replaces the built-in token-efficiency warning guidance; ``None`` follows
        the YAML (and then the built-in default).
    """

    mode: BreakerMode
    window_seconds: float | None = None
    enforce_ceiling: bool | None = None
    session: Mapping[str, float | None] = field(default_factory=dict)
    user: Mapping[str, float | None] = field(default_factory=dict)
    warn_prompt: str | None = None

    def to_json(self) -> str:
        """The stored form."""
        return json.dumps(
            {
                "mode": self.mode.value,
                "window_seconds": self.window_seconds,
                "enforce_ceiling": self.enforce_ceiling,
                "session": dict(self.session),
                "user": dict(self.user),
                "warn_prompt": self.warn_prompt,
            },
            sort_keys=True,
        )

    @classmethod
    def from_json(cls, text: str | None) -> AdminOverride | None:
        """Parse a stored value; absent or unreadable is no override (the YAML applies)."""
        if not text:
            return None
        try:
            raw = json.loads(text)
            if not isinstance(raw, Mapping):
                raise AdminOverrideError("not an object")
            return parse_override(raw)
        except (ValueError, TypeError):
            logger.warning("stored circuit-breaker admin override is unreadable — ignoring it")
            return None


def _limits(raw: Any, scope: str) -> dict[str, float | None]:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise AdminOverrideError(f"{scope} must be an object of limits")
    out: dict[str, float | None] = {}
    for signal, value in raw.items():
        if signal not in SIGNALS_BY_SCOPE[scope]:
            raise AdminOverrideError(f"{scope}.{signal} is not a tunable signal")
        if value is None:
            out[signal] = None
            continue
        if (
            isinstance(value, bool)
            or not isinstance(value, int | float)
            or not math.isfinite(value)
            or value <= 0
        ):
            raise AdminOverrideError(f"{scope}.{signal} must be a positive number or off")
        out[signal] = float(value)
    return out


def parse_override(raw: Mapping[str, Any]) -> AdminOverride:
    """
    Validate a request body or a stored value.

    :param raw: e.g. ``{"mode": "enforce", "window_seconds": 600, "session": {"usd": 3}}``.
    :returns: The override.
    :raises AdminOverrideError: On an unknown mode, signal or key, a window outside
        ``MIN_WINDOW_SECONDS <= window <= MAX_WINDOW_SECONDS``, or a limit that is not positive.
    """
    unknown = set(raw) - {"mode", "window_seconds", "enforce_ceiling", "warn_prompt", *_SCOPES}
    if unknown:
        raise AdminOverrideError(f"unknown setting {sorted(unknown)[0]!r}")
    try:
        mode = BreakerMode(str(raw.get("mode")).strip().lower())
    except ValueError as exc:
        raise AdminOverrideError("mode must be off, audit or enforce") from exc
    window = raw.get("window_seconds")
    if window is not None:
        if (
            isinstance(window, bool)
            or not isinstance(window, int | float)
            or not math.isfinite(window)
            or not MIN_WINDOW_SECONDS <= window <= MAX_WINDOW_SECONDS
        ):
            raise AdminOverrideError(
                f"window_seconds must be between {MIN_WINDOW_SECONDS:g} and {MAX_WINDOW_SECONDS:g}"
            )
        window = float(window)
    ceiling = raw.get("enforce_ceiling")
    if ceiling is not None and not isinstance(ceiling, bool):
        raise AdminOverrideError("enforce_ceiling must be true, false or null")
    try:
        warn_prompt = clean_warn_prompt(raw.get("warn_prompt"))
    except ValueError as exc:
        raise AdminOverrideError(str(exc)) from exc
    return AdminOverride(
        mode=mode,
        warn_prompt=warn_prompt,
        window_seconds=window,
        enforce_ceiling=ceiling,
        session=_limits(raw.get("session"), "session"),
        user=_limits(raw.get("user"), "user"),
    )


def _layer(base: ScopeThresholds, limits: Mapping[str, float | None]) -> ScopeThresholds:
    if not limits:
        return base
    layered = replace(base, **limits)
    if "quota_velocity_percent" in limits:
        # The YAML's own warning level was chosen for the YAML limit; derive it from the new one.
        layered = replace(layered, quota_velocity_warn_percent=None)
    return layered


def apply_override(base: BurnRateSetting, override: AdminOverride | None) -> BurnRateSetting:
    """
    Layer an admin's override over the YAML setting.

    :param base: The setting parsed from the server config.
    :param override: What the admin saved, or ``None`` for the YAML as it is.
    :returns: The effective setting.
    """
    if override is None:
        return base
    return replace(
        base,
        mode=override.mode,
        window_seconds=(
            base.window_seconds if override.window_seconds is None else override.window_seconds
        ),
        enforce_ceiling=(
            base.enforce_ceiling if override.enforce_ceiling is None else override.enforce_ceiling
        ),
        session=_layer(base.session, override.session),
        user=_layer(base.user, override.user),
        warn_prompt=override.warn_prompt or base.warn_prompt,
    )


def config_json(setting: BurnRateSetting, *, multi_user: bool) -> dict[str, Any]:
    """A setting as the admin API shows it."""
    return {
        "mode": setting.mode.value,
        "window_seconds": setting.window_seconds,
        "enforce_ceiling": ceiling_enforced(setting, multi_user=multi_user),
        "session": thresholds_json(setting.session, "session"),
        "user": thresholds_json(setting.user, "user"),
        "warn_prompt": setting.warn_prompt,
    }


class CircuitBreakerAdmin:
    """Holds the YAML baseline and applies admin overrides to the running breaker.

    :param app: The server app; its ``state.circuit_breaker`` follows the breaker installed here.
    :param yaml_setting: The setting parsed from the server config.
    :param override: The override saved when the server started, if any.
    :param install: Builds and installs a breaker for a setting; ``None`` when the
        ``burn_rate_circuit_breaker`` release feature is off.
    :param feature_enabled: Whether the release feature is on; the admin routes answer 404 if not.
    :param multi_user: Whether the server authenticates several users.
    """

    def __init__(
        self,
        *,
        app: FastAPI,
        yaml_setting: BurnRateSetting,
        override: AdminOverride | None,
        install: Callable[[BurnRateSetting], CircuitBreaker | None],
        feature_enabled: bool,
        multi_user: bool,
    ) -> None:
        self.yaml_setting = yaml_setting
        self.override = override
        self.feature_enabled = feature_enabled
        self.multi_user = multi_user
        self._app = app
        self._install = install
        self._lock = threading.Lock()
        self.write_lock = asyncio.Lock()

    @property
    def effective(self) -> BurnRateSetting:
        """The YAML setting with the admin's override on it."""
        return apply_override(self.yaml_setting, self.override)

    def apply(self, override: AdminOverride | None) -> BurnRateSetting:
        """
        Make ``override`` (or the YAML alone, for ``None``) the live setting.

        The running breaker is reconfigured in place. Switching it to ``off`` removes it, as a
        YAML ``mode: off`` would; switching it on from off builds one. Run on the event loop's
        thread, so a new breaker can find the loop.
        """
        from omnigent.runtime.policies.session_fence import set_session_fence_check
        from omnigent.server.circuit_breaker import get_circuit_breaker, set_circuit_breaker

        with self._lock:
            self.override = override
            setting = self.effective
            breaker = get_circuit_breaker()
            if not setting.active:
                if breaker is not None:
                    set_circuit_breaker(None)
                    set_session_fence_check(None)
                self._app.state.circuit_breaker = None
            elif breaker is not None:
                breaker.reconfigure(
                    setting, ceiling=ceiling_enforced(setting, multi_user=self.multi_user)
                )
                self._app.state.circuit_breaker = breaker
            else:
                created = self._install(setting)
                if created is not None:
                    with contextlib.suppress(RuntimeError):
                        created.attach_loop(asyncio.get_running_loop())
                self._app.state.circuit_breaker = created
            return setting
