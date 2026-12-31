"""Constants and standard paths for ``omnigent-sudo-gate`` and ``osudo``."""

from __future__ import annotations

from pathlib import Path

DEFAULT_SUDOERS_DIR = Path("/etc/sudoers.d")
DEFAULT_SUDOERS_PATH = DEFAULT_SUDOERS_DIR / "omnigent"
DEFAULT_CONFIG_DIR = Path("/etc/omnigent")
DEFAULT_CONFIG_D_DIR = DEFAULT_CONFIG_DIR / "sudo-gate.d"
DEFAULT_CONFIG_PATH = DEFAULT_CONFIG_DIR / "sudo-gate.yaml"
DEFAULT_GATE_PATH = Path("/usr/local/libexec/omnigent-sudo-gate")
DEFAULT_RUNTIME_DIR = Path("/usr/local/lib/omnigent-sudo-gate")
DEFAULT_VENV_DIR = DEFAULT_RUNTIME_DIR / "venv"
DEFAULT_WRAPPER_PATH = Path("/usr/local/bin/osudo")
DEFAULT_AUDIT_DIR = Path("/var/log/omnigent-sudo-gate")
DEFAULT_AUDIT_LOG_PATH = DEFAULT_AUDIT_DIR / "audit.jsonl"
DEFAULT_STATE_DIR = Path("/var/lib/omnigent-sudo-gate")
DEFAULT_CONSUMED_DB_PATH = DEFAULT_STATE_DIR / "consumed.db"
DEFAULT_SUDO_BIN = "/usr/bin/sudo"

GATE_RUNTIME_PACKAGES: tuple[str, ...] = (
    "PyJWT>=2.8",
    "cryptography>=41",
    "PyYAML>=6.0",
    "psutil>=5.9",
)
GATE_RUNTIME_IMPORTS: tuple[str, ...] = ("jwt", "cryptography", "yaml", "psutil")

LINUX_SECURE_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
# Deliberately excludes user-writable Homebrew directories on macOS.
DARWIN_SECURE_PATH = "/usr/sbin:/usr/bin:/sbin:/bin"

EXIT_REFUSED = 126
EXIT_NOT_FOUND = 127

OSUDO_TOKEN_HEADER = "X-Omnigent-Osudo-Token"
OSUDO_HOST_ID_HEADER = "X-Omnigent-Host-Id"
# The template ids this gate can verify. A header, not a body field, because a server older than
# templates refuses unknown body fields but ignores a header.
OSUDO_TEMPLATES_HEADER = "X-Omnigent-Osudo-Templates"

ALLOWLISTED_ENV_EXACT: frozenset[str] = frozenset(
    {
        "TERM",
        "LANG",
        "TZ",
        "NO_COLOR",
        "COLORTERM",
    }
)
ALLOWLISTED_ENV_PREFIXES: tuple[str, ...] = ("LC_",)

INTERPRETER_BASENAMES: frozenset[str] = frozenset(
    {
        "sh",
        "bash",
        "zsh",
        "dash",
        "ksh",
        "fish",
        "python",
        "python3",
        "perl",
        "ruby",
        "node",
        "nodejs",
        "env",
        "make",
        "awk",
        "sed",
        "php",
        "pwsh",
    }
)

WRITABLE_WARNING_CODES: frozenset[str] = frozenset(
    {
        "writable_executable",
        "non_root_executable",
        "writable_parent_dir",
        "writable_script_arg",
    }
)

MAX_CLOCK_SKEW_SECONDS = 30
DEFAULT_WAIT_POLL_SECONDS = 25.0
DEFAULT_REQUEST_TIMEOUT_SECONDS = 1800.0
MAX_REQUEST_TIMEOUT_SECONDS = 14400.0
