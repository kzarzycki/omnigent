"""Thin non-setuid ``osudo`` wrapper invoking stock ``sudo`` -> ``omnigent-sudo-gate``."""

from __future__ import annotations

import os
import sys
from collections.abc import Sequence
from pathlib import Path

from omnigent.host.osudo.constants import (
    DEFAULT_GATE_PATH,
    DEFAULT_SUDO_BIN,
    EXIT_REFUSED,
)
from omnigent.host.osudo.security import (
    SHELL_FILTER_HINT,
    SudoGateSecurityError,
    has_privileged_shell_filter,
    resolve_command_argv,
)


def build_sudo_argv(
    user_argv: Sequence[str],
    *,
    gate_path: Path = DEFAULT_GATE_PATH,
    sudo_bin: str = DEFAULT_SUDO_BIN,
    system: str | None = None,
) -> list[str]:
    """Build the exact ``sudo -n /usr/local/libexec/omnigent-sudo-gate -- <cmd...>`` argv.

    Bare command names are resolved strictly against ``SECURE_PATH`` so rules in
    ``/etc/sudoers.d/omnigent`` match canonical absolute executable paths cleanly.
    """
    if not user_argv:
        raise SudoGateSecurityError("Usage: osudo <command> [args...]", exit_code=EXIT_REFUSED)
    resolved = resolve_command_argv(user_argv, system=system)
    return [sudo_bin, "-n", str(gate_path), "--", *resolved]


def main(argv: Sequence[str] | None = None) -> int:
    """Entrypoint for ``/usr/local/bin/osudo``."""
    user_argv = list(sys.argv[1:] if argv is None else argv)
    if not user_argv or user_argv[0] in ("-h", "--help"):
        print("Usage: osudo <command> [args...]", file=sys.stderr)
        return 0 if user_argv else EXIT_REFUSED

    try:
        sudo_argv = build_sudo_argv(user_argv)
    except SudoGateSecurityError as exc:
        print(f"osudo: {exc}", file=sys.stderr)
        return exc.exit_code

    if has_privileged_shell_filter(user_argv):
        # Flushed because execv replaces the process with its buffers unwritten.
        print(f"osudo: hint: {SHELL_FILTER_HINT}", file=sys.stderr, flush=True)

    try:
        os.execv(sudo_argv[0], sudo_argv)
    except OSError as exc:
        print(f"osudo: failed to execute {sudo_argv[0]}: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
