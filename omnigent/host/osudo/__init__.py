"""Zero-daemon passkey-gated sudo via ``/etc/sudoers.d/omnigent`` and ``omnigent-sudo-gate``."""

from __future__ import annotations

from omnigent.host.osudo.constants import (
    DEFAULT_AUDIT_LOG_PATH,
    DEFAULT_CONFIG_D_DIR,
    DEFAULT_CONFIG_PATH,
    DEFAULT_CONSUMED_DB_PATH,
    DEFAULT_GATE_PATH,
    DEFAULT_RUNTIME_DIR,
    DEFAULT_SUDOERS_DIR,
    DEFAULT_SUDOERS_PATH,
    DEFAULT_WRAPPER_PATH,
    EXIT_NOT_FOUND,
    EXIT_REFUSED,
)

__all__ = [
    "DEFAULT_AUDIT_LOG_PATH",
    "DEFAULT_CONFIG_D_DIR",
    "DEFAULT_CONFIG_PATH",
    "DEFAULT_CONSUMED_DB_PATH",
    "DEFAULT_GATE_PATH",
    "DEFAULT_RUNTIME_DIR",
    "DEFAULT_SUDOERS_DIR",
    "DEFAULT_SUDOERS_PATH",
    "DEFAULT_WRAPPER_PATH",
    "EXIT_NOT_FOUND",
    "EXIT_REFUSED",
]
