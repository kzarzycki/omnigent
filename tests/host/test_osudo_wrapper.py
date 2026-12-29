"""``osudo`` hints at the sudoers allowlist when ``sudo -n`` will refuse a command (#3906)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="osudo is POSIX-only")

# argv is ``-n <-ll|-v|gate> ...``; a real script, so the wrapper's execv and stdio are real.
_FAKE_SUDO = """#!/bin/sh
case "$2" in
  -ll) [ "$LC_ALL" = C ] || exit 9  # the labels read below are translated elsewhere
       printf '%s\\n' "$FAKE_LISTING"; echo "listing noise" >&2; exit "$FAKE_LIST_RC" ;;
  -v) exit "$FAKE_VALIDATE_RC" ;;
esac
cat
echo "run stderr" >&2
exit "$FAKE_RUN_RC"
"""

_LAUNCH = (
    "import sys; from omnigent.host.osudo import wrapper as w; "
    "w.build_sudo_argv.__kwdefaults__['sudo_bin'] = sys.argv[1]; "
    "sys.exit(w.main(sys.argv[2:]))"
)

# Listings, not secrets: detect-secrets reads "PASSWORD" as a credential.
_NOPASSWD = "Sudoers entry: x\n    Options: !authenticate"  # pragma: allowlist secret
_PASSWORD_RULE = "Sudoers entry: x\n    Commands:\n\tALL"  # pragma: allowlist secret


def _osudo(sudo_bin: Path, **fake: str) -> subprocess.CompletedProcess[str]:
    env = {"FAKE_LISTING": "", "FAKE_LIST_RC": "0", "FAKE_VALIDATE_RC": "1", "FAKE_RUN_RC": "0"}
    return subprocess.run(
        [sys.executable, "-c", _LAUNCH, str(sudo_bin), "id"],
        input="piped stdin\n",
        capture_output=True,
        text=True,
        env={**env, **fake},
        check=False,
    )


@pytest.fixture
def fake_sudo(tmp_path: Path) -> Path:
    path = tmp_path / "sudo"
    path.write_text(_FAKE_SUDO)
    path.chmod(0o755)
    return path


@pytest.mark.parametrize(
    "fake",
    [
        pytest.param({"FAKE_LIST_RC": "1"}, id="no-matching-rule"),
        pytest.param({"FAKE_LISTING": _PASSWORD_RULE}, id="only-a-password-rule"),
    ],
)
def test_refused_command_gets_the_hint_and_sudos_exit_code(
    fake_sudo: Path, fake: dict[str, str]
) -> None:
    result = _osudo(fake_sudo, FAKE_RUN_RC="1", **fake)

    assert result.returncode == 1
    hint, sudo_stderr = result.stderr.splitlines()
    assert hint.startswith("osudo: hint:")
    for needle in (
        "/etc/sudoers.d/omnigent",
        "`sudo -n -l`",
        "`omnigent host osudo install --allow-all`",
    ):
        assert needle in hint
    assert sudo_stderr == "run stderr"


@pytest.mark.parametrize(
    "fake",
    [
        pytest.param({"FAKE_LISTING": _NOPASSWD}, id="nopasswd-rule"),
        pytest.param(
            {"FAKE_LISTING": _PASSWORD_RULE, "FAKE_VALIDATE_RC": "0"}, id="cached-credentials"
        ),
        pytest.param({"FAKE_LISTING": "/usr/bin/id"}, id="sudo-without-rule-details"),
        pytest.param({"FAKE_LISTING": _NOPASSWD + "\udcff"}, id="undecodable-listing"),
    ],
)
def test_allowed_command_keeps_its_streams_and_exit_code_without_a_hint(
    fake_sudo: Path, fake: dict[str, str]
) -> None:
    result = _osudo(fake_sudo, FAKE_RUN_RC="7", **fake)

    assert (result.returncode, result.stdout, result.stderr) == (
        7,
        "piped stdin\n",
        "run stderr\n",
    )


def test_missing_sudo_is_still_reported(tmp_path: Path) -> None:
    result = _osudo(tmp_path / "absent")

    assert result.returncode == 126
    assert result.stderr.startswith("osudo: failed to execute")
