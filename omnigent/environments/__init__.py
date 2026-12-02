"""
Environments primitive — wraps the existing inner implementation.

This module is the canonical OS-environment surface for new code
(per ``designs/SERVER_HARNESS_CONTRACT.md`` §Environments — unified
subprocess spawning). It re-exports the ``OSEnvironment`` ABC, the
in-process ``CallerProcessOSEnvironment`` impl, the
``create_os_environment`` factory, and the ``OSEnvSpec`` /
``OSEnvSandboxSpec`` dataclasses from ``omnigent.inner`` without
copying or re-implementing any logic.

New consumers (the ``sys_os_*`` builtins, the ``sys_terminal_*``
facade once it lands, the eventual unified ``run_subprocess``
primitive) target this module instead of reaching into
``inner.os_env`` / ``inner.datamodel`` directly. Legacy consumers
inside ``inner/`` keep importing from those modules unchanged
during the transition; both import locations stay valid until the
inner sunset gate is met (see §Deletions).

The unified subprocess primitive (``run_subprocess(env, cmd,
...)``) the contract describes is intentionally NOT defined yet:
no consumer in this PR needs it, and adding it speculatively would
violate "bare minimum implementation". It will land alongside the
first consumer that actually needs subprocess argv shaping driven
by an ``OSEnvSpec`` (Phase 2 step 9 / 12 / 11 candidates).
"""

from __future__ import annotations

from typing import Any

from omnigent.harness_aliases import is_native_harness
from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
from omnigent.inner.os_env import (
    CallerProcessOSEnvironment,
    OSEnvironment,
    create_os_environment,
    default_os_env_spec_for_type,
)


def effective_os_env_for_harness(
    spec: Any,
    harness: str | None,
) -> OSEnvSpec | None:
    """Return *spec*'s OS environment, defaulting to ``caller_process`` for native harnesses.

    Native CLI harnesses always run a local CLI directly on the session's
    workspace, so a custom agent YAML that omits ``os_env`` (e.g. a
    ``claude-native`` agent with custom ``settings``) still has an unconfined
    ``caller_process`` workspace — matching the built-in native wrapper specs.
    Non-native specs without ``os_env`` keep ``None`` so headless agents never
    expose the filesystem API.
    """
    if spec is None:
        return None
    declared = getattr(spec, "os_env", None)
    if declared is not None:
        return declared
    if is_native_harness(harness):
        return OSEnvSpec(type="caller_process", cwd=".", sandbox=OSEnvSandboxSpec(type="none"))
    return None


__all__ = [
    "CallerProcessOSEnvironment",
    "OSEnvSandboxSpec",
    "OSEnvSpec",
    "OSEnvironment",
    "create_os_environment",
    "default_os_env_spec_for_type",
    "effective_os_env_for_harness",
]
