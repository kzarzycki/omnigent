"""Exercise antigravity-native TUI injection into a real tmux pane scrolled back in copy-mode."""

from __future__ import annotations

import contextlib
import json
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest

from omnigent.harnesses.antigravity_native import bridge

pytestmark = [
    pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux is required"),
    pytest.mark.timeout(20),
]

# Stand-in for agy's composer: emits scrollback history above a bordered prompt
# box so scrolling up in tmux copy-mode hides the live composer from capture-pane.
_TERMINAL = r"""
import json
import os
import sys
import tty
from pathlib import Path

received, delivered = map(Path, sys.argv[1:3])
tty.setraw(sys.stdin.fileno())
sys.stdout.write("\x1b[?2004h")

for index in range(1, 121):
    sys.stdout.write(f"OLD_SCROLLBACK_LINE_{index:03d}\r\n")
sys.stdout.flush()


def render(draft="", footer="? for shortcuts"):
    rule = "─" * min(80, os.get_terminal_size().columns)
    sys.stdout.write(
        "\x1b[H\x1b[2J"
        + "Recent output\r\n"
        + rule
        + "\r\n> "
        + draft
        + "\r\n"
        + rule
        + "\r\n"
        + footer
        + "\r\n"
    )
    sys.stdout.flush()


render()
buffer = b""
draft = ""
messages = []
while True:
    chunk = os.read(sys.stdin.fileno(), 65536)
    with received.open("ab") as log:
        log.write(chunk)
    buffer += chunk
    if b"\x01" in buffer or b"\x0b" in buffer:
        # C-a / C-k clear the current draft before pasting.
        draft = ""
        buffer = buffer.replace(b"\x01", b"").replace(b"\x0b", b"")
        render(draft)
    if b"\x1b[200~" in buffer and b"\x1b[201~" in buffer:
        pasted, buffer = buffer.split(b"\x1b[200~", 1)[1].split(b"\x1b[201~", 1)
        draft = pasted.decode("utf-8", errors="replace").strip()
        render(draft)
    if draft and b"\r" in buffer:
        messages.append(draft)
        delivered.write_text(json.dumps(messages), encoding="utf-8")
        draft = ""
        buffer = b""
        render("", footer="esc to cancel")
"""


@dataclass(frozen=True)
class _Pane:
    """A live tmux pane running the stand-in agy composer."""

    tmux: list[str]
    bridge_dir: Path
    received: Path
    delivered: Path

    def in_mode(self) -> bool:
        """Return whether tmux reports the pane in copy-mode (or another mode)."""
        result = subprocess.run(
            [*self.tmux, "display-message", "-p", "-t", "main", "#{pane_in_mode}"],
            check=True,
            capture_output=True,
            text=True,
            timeout=5,
        )
        return result.stdout.strip() == "1"

    def scroll_position(self) -> int:
        """Return tmux's copy-mode scroll offset (0 when at the live bottom)."""
        result = subprocess.run(
            [*self.tmux, "display-message", "-p", "-t", "main", "#{scroll_position}"],
            check=True,
            capture_output=True,
            text=True,
            timeout=5,
        )
        raw = result.stdout.strip()
        return int(raw) if raw else 0

    def scroll_to_top_of_history(self) -> None:
        """Enter copy-mode and scroll to top of scrollback history."""
        subprocess.run(
            [*self.tmux, "copy-mode", "-t", "main"],
            check=True,
            capture_output=True,
            timeout=5,
        )
        subprocess.run(
            [*self.tmux, "send-keys", "-X", "-t", "main", "history-top"],
            check=True,
            capture_output=True,
            timeout=5,
        )
        assert self.in_mode(), "Expected the pane to be in copy-mode after scrolling back."
        assert self.scroll_position() > 0, "Expected a non-zero copy-mode scroll offset."


@pytest.fixture(params=["emacs", "vi"])
def pane(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[_Pane]:
    """Start the stand-in agy composer in tmux with the parametrized copy-mode key table."""
    mode_keys: str = request.param
    terminal = tmp_path / "terminal.py"
    terminal.write_text(_TERMINAL, encoding="utf-8")
    received = tmp_path / "received.bin"
    delivered = tmp_path / "delivered.json"
    # A short /tmp socket path stays under the Unix socket path limit.
    with tempfile.TemporaryDirectory(prefix="agy-copy-", dir="/tmp") as socket_dir:
        socket_path = Path(socket_dir) / "tmux.sock"
        tmux = ["tmux", "-S", str(socket_path)]
        command = shlex.join([sys.executable, str(terminal), str(received), str(delivered)])
        try:
            subprocess.run(
                [
                    *tmux,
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
                ],
                check=True,
                capture_output=True,
                timeout=5,
            )
            subprocess.run(
                [*tmux, "set-option", "-g", "mode-keys", mode_keys],
                check=True,
                capture_output=True,
                timeout=5,
            )
            bridge_dir = tmp_path / "bridge"
            bridge.write_tmux_target(bridge_dir, socket_path=socket_path, tmux_target="main")
            deadline = time.monotonic() + 5.0
            while "? for shortcuts" not in bridge._capture_pane(str(socket_path), "main"):
                assert time.monotonic() < deadline, "The stand-in agy composer never rendered."
                time.sleep(0.05)
            yield _Pane(tmux=tmux, bridge_dir=bridge_dir, received=received, delivered=delivered)
        finally:
            with contextlib.suppress(subprocess.SubprocessError):
                subprocess.run([*tmux, "kill-server"], check=False, capture_output=True, timeout=5)


def test_inject_user_message_exits_scrolled_copy_mode_and_submits(pane: _Pane) -> None:
    """A web message sent while scrolled back in copy-mode exits copy-mode and submits."""
    pane.scroll_to_top_of_history()

    bridge.inject_user_message_via_tui(
        pane.bridge_dir,
        content="SENT_WHILE_SCROLLED_BACK",
        timeout_s=5.0,
    )

    assert json.loads(pane.delivered.read_text(encoding="utf-8")) == ["SENT_WHILE_SCROLLED_BACK"]
    assert not pane.in_mode(), "Delivery should return the pane to the live bottom view."
    assert pane.scroll_position() == 0, "Scrollback offset should reset to the live bottom."


def test_send_interaction_keys_exits_copy_mode_before_delivering_keys(pane: _Pane) -> None:
    """Interaction keys sent while the pane is in copy-mode reach the pane, not copy-mode."""
    pane.scroll_to_top_of_history()

    bridge.send_interaction_keys_via_tui(pane.bridge_dir, "1", "Enter")

    deadline = time.monotonic() + 5.0
    data = b""
    while time.monotonic() < deadline:
        data = pane.received.read_bytes() if pane.received.exists() else b""
        if b"1\r" in data:
            break
        time.sleep(0.05)
    assert b"1\r" in data, f"expected interaction keys in pane input, got {data!r}"
    assert not pane.in_mode(), "send_interaction_keys_via_tui should leave copy-mode."
