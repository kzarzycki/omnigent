"""Non-blocking hint for output filtering inside a privileged ``sh -c`` shell."""

from __future__ import annotations

import io
import os
import subprocess
import sys
from pathlib import Path

import pytest

from omnigent.host.osudo import wrapper
from omnigent.host.osudo.gate import run_gate
from omnigent.host.osudo.security import SHELL_FILTER_HINT, has_privileged_shell_filter
from omnigent.server.routes.approvals import ApprovalRiskWarning
from tests.host.test_sudo_gate import GrantSigner, _StubBrokerClient, _write_gate_config


@pytest.mark.parametrize(
    "argv",
    [
        ["bash", "-c", "docker ps -a | head"],
        ["sh", "-c", "du -xhd1 /var | sort -hr"],
        ["bash", "-c", "df -h 2>/dev/null"],
        ["dash", "-c", "df 2> /dev/null"],
        ["/usr/bin/zsh", "-c", "journalctl |& less"],
        ["/bin/bash", "-lc", "ps aux|wc -l"],
        ["bash", "-o", "pipefail", "-c", "a | b"],
        ["bash", "-eo", "pipefail", "-c", "a | b"],
        ["bash", "-O", "extglob", "-c", "a | b"],
        ["bash", "--rcfile", "/etc/rc", "-c", "a | b"],
        ["bash", "--norc", "-c", "-x", "a | b"],
        ["bash", "-c", "--", "a | b"],
        ["bash", "-c", "df > /tmp/out; grep x /tmp/out"],
        ["bash", "-c", "cd /var && /usr/bin/sort log"],
        ["bash", "-c", "true\n  tail -n 3 /var/log/syslog"],
        ["bash", "-c", 'echo "$(df | head -1)"'],
        ["bash", "-c", "echo `head -1 /etc/shadow`"],
        ["bash", "-c", 'echo "$x" | tee "y"'],
        ["bash", "-c", "echo \\' | cat"],
        ["bash", "-c", "echo a#b | cat"],
        ["bash", "-c", "--", "-x | b"],
        ["bash", "-c", "-", "a | b"],
        ["bash", "--init-file", "/etc/rc", "-c", "a | b"],
        ["bash", "-c", 'echo "`head -1 /etc/shadow`"'],
        *(
            ["sh", "-c", f"{name} x"]
            for name in ("grep", "sort", "head", "tail", "awk", "sed", "cut", "wc")
        ),
    ],
)
def test_flags_shell_commands_that_filter_output(argv: list[str]) -> None:
    assert has_privileged_shell_filter(argv)


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["docker", "ps", "-a"],
        ["grep", "root", "/etc/shadow"],
        ["bash"],
        ["bash", "-c"],
        ["bash", "script.sh", "-c", "a | b"],
        ["bash", "-x", "a | b"],
        ["zsh", "--xtrace", "a | b"],  # a long option's "c" is not -c
        ["bash", "--", "-c", "a | b"],
        ["bash", "-", "-c", "a | b"],
        ["bash", "+c", "a | b"],
        ["python3", "-c", "print(1 | 2)"],
        ["bash", "-c", "systemctl daemon-reload"],
        ["bash", "-c", "test -e /x || reboot"],
        ["bash", "-c", "date >| /tmp/stamp"],
        ["bash", "-c", "apt-get install -y grep sed"],
        ["bash", "-c", "echo 'a | b'"],
        ["bash", "-c", 'echo "a | b; head"'],
        ["bash", "-c", "echo a \\| b"],
        ["bash", "-c", "reboot # then | head"],
        ["bash", "-c", "ls /x 12>/dev/null"],
        ["bash", "-c", "cmd >/dev/null"],
        ["bash", "-c", "sort=1; headctl status; ./sed.sh"],
    ],
)
def test_ignores_direct_commands_and_unfiltered_shells(argv: list[str]) -> None:
    assert not has_privileged_shell_filter(argv)


@pytest.mark.parametrize(("command", "hinted"), [("df | head", True), ("df -h", False)])
def test_gate_puts_hint_on_approval_request_without_blocking(
    tmp_path: Path, command: str, hinted: bool
) -> None:
    signer = GrantSigner()
    cfg = _write_gate_config(tmp_path, signer, allowed_uids=[1000], allow_unattributed=True)
    broker = _StubBrokerClient(signer=signer, host_id="a" * 32)
    executed: list[object] = []

    run_gate(
        ["--", "/bin/sh", "-c", command],
        config_path=cfg,
        env={"SUDO_UID": "1000", "SUDO_GID": "1000"},
        cwd=str(tmp_path),
        check_root=False,
        broker_client=broker,
        exec_fn=lambda *args: executed.append(args),
        attribution_fn=lambda _uid: None,
        stderr=io.StringIO(),
    )

    assert executed
    sent = [ApprovalRiskWarning(**w) for w in broker.submitted_payloads[0]["risk_warnings"]]
    assert [(w.severity, w.message) for w in sent if w.code == "shell_output_filter"] == (
        [("warning", SHELL_FILTER_HINT)] if hinted else []
    )


@pytest.mark.parametrize(("command", "hinted"), [("df | head", True), ("df -h", False)])
def test_wrapper_hints_on_stderr_and_still_runs_sudo(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: str,
    hinted: bool,
) -> None:
    executed: list[list[str]] = []
    monkeypatch.setattr(os, "execv", lambda _path, argv: executed.append(argv))

    assert wrapper.main(["sh", "-c", command]) == 0

    assert executed[0][-2:] == ["-c", command]
    assert (SHELL_FILTER_HINT in capsys.readouterr().err) is hinted


def test_hint_survives_the_real_exec(tmp_path: Path) -> None:
    """The hint must reach a piped stderr before ``execv`` replaces the process."""
    code = (
        "from omnigent.host.osudo import wrapper\n"
        "wrapper.build_sudo_argv = lambda argv: ['/bin/echo', 'ran']\n"
        "raise SystemExit(wrapper.main(['sh', '-c', 'df | head']))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=60, check=True
    )
    assert result.stdout == "ran\n"
    assert SHELL_FILTER_HINT in result.stderr
