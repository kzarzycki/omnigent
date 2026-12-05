"""Per-harness and per-model default permission modes for new sessions.

Configured in the server config file (``<data_dir>/config.yaml`` or
``OMNIGENT_CONFIG``) under ``default_permission_modes``, alongside
``blocked_models`` and ``blocked_efforts``::

    default_permission_modes:
      harnesses:
        antigravity-native: skip
        claude-native: acceptEdits
      models:
        example-model-opus: bypassPermissions
        example-model-safe: default

Lookup order: explicit session mode (``permission_mode`` or
``terminal_launch_args``), then the creating session's mode (same host),
then model default, then harness default, then ``None``. Shipped defaults map
``antigravity-native`` to ``"skip"`` (``--dangerously-skip-permissions``) and leave all
other harnesses unset.
Setting a harness entry to ``null`` clears a shipped default.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from omnigent.acp_permission_mode import ACP_PERMISSION_MODES
from omnigent.harness_aliases import canonicalize_harness
from omnigent.native.permission_modes import PERMISSION_LAUNCH_ARGS, mode_for_launch_args

logger = logging.getLogger(__name__)

DEFAULT_PERMISSION_MODES_KEY = "default_permission_modes"

#: Shipped per-harness defaults applied when config does not override or clear them.
SHIPPED_DEFAULT_PERMISSION_MODES: Mapping[str, str] = MappingProxyType(
    {
        "antigravity-native": "skip",
    }
)

# Context-window variant suffix, e.g. ``example-model[1m]`` -> ``example-model``.
_VARIANT_SUFFIX = re.compile(r"\[[^\[\]]*\]$")

# Cross-vocabulary bypass aliases accepted for antigravity-native.
_ANTIGRAVITY_BYPASS_ALIASES = frozenset({"bypass", "bypasspermissions"})


def _normalized_model_key(model: str) -> str:
    return model.strip().casefold()


def _base_model_key(model: str) -> str:
    return _VARIANT_SUFFIX.sub("", model.strip()).casefold()


def normalize_permission_mode_for_harness(harness: str | None, mode: str | None) -> str | None:
    """Return the canonical permission mode for *harness*, or ``None`` if invalid."""
    if not harness or not isinstance(mode, str):
        return None
    cleaned = mode.strip()
    if not cleaned:
        return None
    canonical = canonicalize_harness(harness) or harness
    if canonical == "acp":
        return cleaned if cleaned in ACP_PERMISSION_MODES else None
    if canonical == "antigravity-native" and cleaned.casefold() in _ANTIGRAVITY_BYPASS_ALIASES:
        return "skip"
    modes = PERMISSION_LAUNCH_ARGS.get(canonical)
    if modes is None:
        return None
    return cleaned if cleaned in modes else None


@dataclass(frozen=True)
class DefaultPermissionModes:
    """Resolved per-harness and per-model default permission modes."""

    harnesses: Mapping[str, str] = MappingProxyType({})
    models: Mapping[str, str] = MappingProxyType({})

    def resolve(
        self,
        *,
        harness: str | None,
        model: str | None = None,
        explicit_mode: str | None = None,
        explicit_launch_args: list[str] | None = None,
    ) -> str | None:
        """Resolve the effective permission mode in precedence order.

        Precedence:
        1. Explicit ``permission_mode``.
        2. Explicit ``terminal_launch_args`` (including an empty list).
        3. Configured model default (exact case-insensitive, then base model
           without ``[...]`` suffix).
        4. Configured (or shipped) harness default.
        5. ``None``.
        """
        canonical = (canonicalize_harness(harness) or harness) if harness else None
        if explicit_mode is not None:
            return normalize_permission_mode_for_harness(canonical, explicit_mode) or explicit_mode
        if explicit_launch_args is not None:
            return mode_for_launch_args(canonical, explicit_launch_args)
        if canonical is None:
            return None

        if model and self.models:
            exact = _normalized_model_key(model)
            base = _base_model_key(model)
            matched_raw: str | None = None
            for configured_model, configured_mode in self.models.items():
                if _normalized_model_key(configured_model) == exact:
                    matched_raw = configured_mode
                    break
            if matched_raw is None:
                for configured_model, configured_mode in self.models.items():
                    if _base_model_key(configured_model) == base:
                        matched_raw = configured_mode
                        break
            if matched_raw is not None:
                normalized = normalize_permission_mode_for_harness(canonical, matched_raw)
                if normalized is not None:
                    return normalized
                logger.warning(
                    "server config %s.models[%r]=%r is not valid for harness %r — ignoring",
                    DEFAULT_PERMISSION_MODES_KEY,
                    model,
                    matched_raw,
                    canonical,
                )

        return self.harnesses.get(canonical)

    def config(self) -> dict[str, dict[str, str]]:
        """Return the public block surfaced by ``GET /v1/info``."""
        return {
            "harnesses": dict(self.harnesses),
            "models": dict(self.models),
        }


def load_default_permission_modes(config: Mapping[str, Any] | None) -> DefaultPermissionModes:
    """Parse ``default_permission_modes`` from the loaded server config.

    Malformed entries warn and are ignored rather than crashing server startup.
    """
    harnesses: dict[str, str] = dict(SHIPPED_DEFAULT_PERMISSION_MODES)
    models: dict[str, str] = {}

    raw = config.get(DEFAULT_PERMISSION_MODES_KEY) if isinstance(config, Mapping) else None
    if raw is None:
        return DefaultPermissionModes(
            harnesses=MappingProxyType(harnesses),
            models=MappingProxyType(models),
        )
    if not isinstance(raw, Mapping):
        logger.warning(
            "server config %s must be a mapping — using shipped defaults",
            DEFAULT_PERMISSION_MODES_KEY,
        )
        return DefaultPermissionModes(
            harnesses=MappingProxyType(harnesses),
            models=MappingProxyType(models),
        )

    raw_harnesses = raw.get("harnesses")
    if raw_harnesses is not None:
        if not isinstance(raw_harnesses, Mapping):
            logger.warning(
                "server config %s.harnesses must be a mapping — ignoring",
                DEFAULT_PERMISSION_MODES_KEY,
            )
        else:
            for raw_harness, raw_mode in raw_harnesses.items():
                if not isinstance(raw_harness, str) or not raw_harness.strip():
                    logger.warning(
                        "server config %s.harnesses key %r must be a non-empty string — ignoring",
                        DEFAULT_PERMISSION_MODES_KEY,
                        raw_harness,
                    )
                    continue
                canonical = canonicalize_harness(raw_harness.strip()) or raw_harness.strip()
                if raw_mode is None or (isinstance(raw_mode, str) and not raw_mode.strip()):
                    harnesses.pop(canonical, None)
                    continue
                normalized = normalize_permission_mode_for_harness(canonical, raw_mode)
                if normalized is None:
                    logger.warning(
                        "server config %s.harnesses[%r]=%r is invalid — ignoring",
                        DEFAULT_PERMISSION_MODES_KEY,
                        raw_harness,
                        raw_mode,
                    )
                    continue
                harnesses[canonical] = normalized

    raw_models = raw.get("models")
    if raw_models is not None:
        if not isinstance(raw_models, Mapping):
            logger.warning(
                "server config %s.models must be a mapping — ignoring",
                DEFAULT_PERMISSION_MODES_KEY,
            )
        else:
            for raw_model, raw_mode in raw_models.items():
                if not isinstance(raw_model, str) or not raw_model.strip():
                    logger.warning(
                        "server config %s.models key %r must be a non-empty string — ignoring",
                        DEFAULT_PERMISSION_MODES_KEY,
                        raw_model,
                    )
                    continue
                if raw_mode is None or (isinstance(raw_mode, str) and not raw_mode.strip()):
                    continue
                if not isinstance(raw_mode, str):
                    logger.warning(
                        "server config %s.models[%r]=%r must be a string — ignoring",
                        DEFAULT_PERMISSION_MODES_KEY,
                        raw_model,
                        raw_mode,
                    )
                    continue
                models[raw_model.strip()] = raw_mode.strip()

    return DefaultPermissionModes(
        harnesses=MappingProxyType(harnesses),
        models=MappingProxyType(models),
    )
