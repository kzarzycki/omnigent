"""Shared fork-history preamble staging, wrapping, and stripping for native harnesses.

Native harnesses whose vendor conversation store is opaque or server-backed
cannot rebuild a local resumable transcript file on fork. Instead, the runner
stages the prior Omnigent turns in the fork's bridge directory, the executor
prepends them to the first injected user message inside sentinel tags, and the
read/mirror path strips that sentinel block so the Omnigent timeline does not
duplicate the copied history.
"""

from __future__ import annotations

import contextlib
import re
from pathlib import Path

_FORK_PREAMBLE_FILE = "fork_preamble.txt"
FORK_HISTORY_OPEN_TAG = "<omnigent_fork_history>"
FORK_HISTORY_CLOSE_TAG = "</omnigent_fork_history>"
_FORK_HISTORY_HEADER = "This session was forked. Here is the conversation so far:"
_FORK_HISTORY_FOOTER = "(End of prior conversation. Please continue from here.)"

_FORK_HISTORY_RE = re.compile(
    rf"\A\s*(?:{re.escape(FORK_HISTORY_OPEN_TAG)}\n.*?{re.escape(FORK_HISTORY_CLOSE_TAG)}"
    rf"|{re.escape(FORK_HISTORY_OPEN_TAG)}\n.*)",
    re.DOTALL,
)


def write_fork_preamble(bridge_dir: Path, preamble: str) -> None:
    """Persist a fork's prior-conversation preamble for the executor to consume.

    :param bridge_dir: Per-session bridge directory.
    :param preamble: Rendered prior-conversation text; blank writes nothing.
    """
    if not preamble.strip():
        return
    bridge_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    (bridge_dir / _FORK_PREAMBLE_FILE).write_text(preamble, encoding="utf-8")


def read_fork_preamble(bridge_dir: Path) -> str | None:
    """Read the staged fork preamble without consuming it.

    Read and clear are kept separate so a failed first injection retries with
    the prior history intact instead of silently dropping it.

    :param bridge_dir: Per-session bridge directory.
    :returns: Staged preamble text, or ``None`` when absent or empty.
    """
    try:
        text = (bridge_dir / _FORK_PREAMBLE_FILE).read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None
    return text or None


def clear_fork_preamble(bridge_dir: Path) -> None:
    """Remove the staged fork preamble after it has been delivered.

    :param bridge_dir: Per-session bridge directory.
    """
    with contextlib.suppress(OSError):
        (bridge_dir / _FORK_PREAMBLE_FILE).unlink()


def _neutralize_fork_sentinels(text: str) -> str:
    """Defang literal sentinel tags in replayed text so only one real pair exists."""
    return text.replace(FORK_HISTORY_OPEN_TAG, "[omnigent_fork_history]").replace(
        FORK_HISTORY_CLOSE_TAG, "[/omnigent_fork_history]"
    )


def wrap_fork_preamble(preamble: str, user_text: str) -> str:
    """Frame prior-conversation text ahead of the fork's first user message.

    :param preamble: Rendered prior-conversation transcript.
    :param user_text: The user's first message in the forked session.
    :returns: The sentinel-fenced transcript followed by *user_text*.
    """
    return (
        f"{FORK_HISTORY_OPEN_TAG}\n"
        f"{_FORK_HISTORY_HEADER}\n\n"
        f"{_neutralize_fork_sentinels(preamble)}\n\n"
        f"{_FORK_HISTORY_FOOTER}\n"
        f"{FORK_HISTORY_CLOSE_TAG}\n\n"
        f"{user_text}"
    )


def strip_fork_preamble(text: str) -> str:
    """Remove a leading injected fork-history sentinel block from a mirrored user turn.

    Only a sentinel block at the start of *text* is stripped (once), so literal
    sentinel tags inside the user's own message survive untouched on both plain
    and forked turns. An unterminated leading block strips to end-of-text so a
    truncated paste never leaks raw history into the timeline.

    :param text: Raw user-turn text reported by the native harness.
    :returns: User-turn text with the leading injected fork-history block removed.
    """
    stripped, count = _FORK_HISTORY_RE.subn("", text, count=1)
    if not count:
        return text
    return stripped.strip()
