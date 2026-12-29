"""Thin non-setuid ``osudo`` wrapper invoking stock ``sudo`` -> ``omnigent-sudo-gate``."""

from __future__ import annotations

import os
import subprocess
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


_HINT = (
    "osudo: hint: sudo will not run this command without a password, most likely because "
    "/etc/sudoers.d/omnigent does not allow it. Check your rules with `sudo -n -l`, or allow "
    "every command (each one still needs the gate's approval) with "
    "`omnigent host osudo install --allow-all`."
)


def _sudo_needs_password(sudo_argv: Sequence[str]) -> bool:
    """Whether ``sudo -n`` will refuse *sudo_argv*, found by listing it without running it.

    A probe rather than reading the real run's stderr, so that run stays a plain ``execv``.
    """
    sudo_bin, flag, *command = sudo_argv
    env = {**os.environ, "LC_ALL": "C"}

    def probe(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sudo_bin, flag, *args],
            check=False,
            capture_output=True,
            text=True,
            errors="replace",
            env=env,
        )

    listing = probe("-ll", *command)
    if listing.returncode != 0:
        return True
    # A password-protected rule (e.g. the sudo group's) also lists as allowed. Sudo releases
    # that do not describe the matched rule print no "Sudoers entry:", so get no hint here.
    if "Sudoers entry:" not in listing.stdout or "!authenticate" in listing.stdout:
        return False
    return probe("-v").returncode != 0  # cached credentials let the run through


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
        print(f"osudo: hint: {SHELL_FILTER_HINT}", file=sys.stderr)

    try:
        if _sudo_needs_password(sudo_argv):
            print(_HINT, file=sys.stderr)
        os.execv(sudo_argv[0], sudo_argv)
    except OSError as exc:
        print(f"osudo: failed to execute {sudo_argv[0]}: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
