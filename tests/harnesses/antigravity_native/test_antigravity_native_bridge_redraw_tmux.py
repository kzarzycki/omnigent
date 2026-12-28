"""Deliver a turn into a real tmux pane whose agy stand-in did not redraw its input box."""

from __future__ import annotations

import json
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from omnigent.harnesses.antigravity_native import bridge

pytestmark = [
    pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux is required"),
    pytest.mark.timeout(20),
]

# Stand-in for a stale agy: only past turns are on screen, ruled off like its composer,
# and the composer is drawn once SIGWINCH makes it redraw.
_TERMINAL = r"""
import json
import os
import signal
import sys
import tty
from pathlib import Path

delivered = Path(sys.argv[1])
tty.setraw(sys.stdin.fileno())
sys.stdout.write("\x1b[?2004h")
draft = ""
footer = "? for shortcuts"


def rule():
    return "─" * min(80, os.get_terminal_size().columns)


def show(rows):
    sys.stdout.write("\x1b[H\x1b[2J" + "\r\n".join(rows))
    sys.stdout.flush()


def composer(*_):
    show([rule(), "> " + draft, rule(), footer])


past = [rule(), "> list the files", "● Bash(ls)", "  README.md"]
show(past + [rule(), "> run the tests", "● Bash(pytest)", "  All tests passed."])
signal.signal(signal.SIGWINCH, composer)
buffer = b""
while True:
    buffer += os.read(sys.stdin.fileno(), 65536)
    if b"\x1b[200~" in buffer and b"\x1b[201~" in buffer:
        pasted, buffer = buffer.split(b"\x1b[200~", 1)[1].split(b"\x1b[201~", 1)
        draft = pasted.decode("utf-8", errors="replace").strip()
        composer()
    if draft and b"\r" in buffer:
        delivered.write_text(json.dumps([draft]), encoding="utf-8")
        draft, footer, buffer = "", "esc to cancel", b""
        composer()
"""


@pytest.mark.parametrize("window_size", [None, "manual"], ids=["inherited", "manual"])
def test_stale_agy_screen_is_redrawn_and_takes_the_turn(
    tmp_path: Path, window_size: str | None
) -> None:
    """The resize bounce reaches the pane as SIGWINCH and leaves its size as it was."""
    terminal = tmp_path / "terminal.py"
    terminal.write_text(_TERMINAL, encoding="utf-8")
    delivered = tmp_path / "delivered.json"
    bridge_dir = tmp_path / "bridge"
    # A short /tmp socket path stays under the Unix socket path limit.
    with tempfile.TemporaryDirectory(prefix="agy-redraw-", dir="/tmp") as socket_dir:
        socket_path = Path(socket_dir) / "tmux.sock"
        tmux = ["tmux", "-S", str(socket_path)]

        def run(*args: str) -> str:
            return subprocess.run(
                [*tmux, *args], check=True, capture_output=True, text=True, timeout=5
            ).stdout.strip()

        def size() -> tuple[str, str]:
            return (
                run("display-message", "-p", "-t", "main", "#{window_width}x#{window_height}"),
                run("show-options", "-w", "-t", "main", "window-size"),
            )

        command = shlex.join([sys.executable, str(terminal), str(delivered)])
        try:
            run(
                "-f",
                "/dev/null",
                "new-session",
                "-d",
                "-s",
                "main",
                "-x",
                "100",
                "-y",
                "24",
                command,
            )
            if window_size is None:
                run("set-option", "-wu", "-t", "main", "window-size")
            else:
                run("set-option", "-w", "-t", "main", "window-size", window_size)
            before = size()
            bridge.write_tmux_target(bridge_dir, socket_path=socket_path, tmux_target="main")

            bridge.inject_user_message_via_tui(bridge_dir, content="hello agy", timeout_s=10.0)

            assert json.loads(delivered.read_text(encoding="utf-8")) == ["hello agy"]
            assert size() == before
        finally:
            subprocess.run([*tmux, "kill-server"], check=False, capture_output=True, timeout=5)
