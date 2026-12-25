#!/usr/bin/env python3
"""The context-rotation guard of a long-lived session (references/handover.md, "Context rotation").

    state_handoff.py check-state <path>
    state_handoff.py check-rotation --threshold N --overhead N --summary N --last-compact-sec N|never
                                    [--margin N] [--cooldown-sec N]

``check-state`` reads a ``STATE.md`` handoff: at most 8 KiB, with the headings ``Active Missions``,
``Open Decisions`` and ``Next Actions``. ``check-rotation`` says whether the session may compact or rotate at
``--threshold`` tokens: the threshold is at least 150,000, the estimated post-compaction context
(``--overhead``, the fixed system, tool and MCP tokens, plus ``--summary``, the summary budget) leaves at least
``--margin`` tokens below it, and ``--last-compact-sec``, the seconds since the last compaction, is at least
``--cooldown-sec``. It only answers: it compacts, restarts and ends nothing.

Exit 0 allows; exit 1 refuses and prints each reason; exit 2 is bad input or an unreadable file.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

MAX_STATE_BYTES = 8 * 1024
SECTIONS = ("Active Missions", "Open Decisions", "Next Actions")
# below this, the fixed overhead plus a summary lands near the trigger and the session compacts again and again
FLOOR_TOKENS = 150_000
DEFAULT_MARGIN_TOKENS = 40_000
DEFAULT_COOLDOWN_SEC = 1800

_HEADING = re.compile(r" {0,3}#{1,6}\s+(.*?)(?:\s+#+)?\s*$")
_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)$")


def headings(text: str) -> set[str]:
    """The markdown headings of ``text``, lower-cased; a line inside a code fence is no heading."""
    found: set[str] = set()
    fence = ""
    for line in text.splitlines():
        marker = _FENCE.match(line)
        if fence:
            # only a bare fence of the same character, at least as long, closes the block
            if marker and marker[1].startswith(fence) and not marker[2].strip():
                fence = ""
        elif marker:
            fence = marker[1]
        elif heading := _HEADING.match(line):
            found.add(heading[1].lower())
    return found


def check_state(data: bytes) -> list[str]:
    """Why ``data`` is no valid ``STATE.md``; empty when it is one."""
    reasons = []
    if len(data) > MAX_STATE_BYTES:
        reasons.append(f"{len(data)} bytes is over the {MAX_STATE_BYTES}-byte cap")
    found = headings(data.decode("utf-8-sig"))
    reasons += [f"missing section: {name}" for name in SECTIONS if name.lower() not in found]
    return reasons


def check_rotation(
    threshold: int,
    overhead: int,
    summary: int,
    last_compact_sec: int | None,
    margin: int = DEFAULT_MARGIN_TOKENS,
    cooldown_sec: int = DEFAULT_COOLDOWN_SEC,
) -> list[str]:
    """Why the session may not compact or rotate at ``threshold``; empty when it may.

    ``last_compact_sec`` is the seconds since the last compaction, ``None`` for a session never compacted.
    """
    reasons = []
    if threshold < FLOOR_TOKENS:
        reasons.append(f"threshold {threshold} is under the {FLOOR_TOKENS}-token floor")
    headroom = threshold - overhead - summary
    if headroom < margin:
        reasons.append(
            f"headroom {headroom} tokens after compaction is under the {margin}-token margin"
        )
    if last_compact_sec is not None and last_compact_sec < cooldown_sec:
        reasons.append(
            f"last compaction was {last_compact_sec}s ago, under the {cooldown_sec}s cooldown"
        )
    return reasons


def _count(value: str) -> int:
    number = int(value)
    if number < 0:
        raise argparse.ArgumentTypeError(f"{value} is negative")
    return number


def _since(value: str) -> int | None:
    return None if value == "never" else _count(value)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check-state").add_argument("path", type=Path)
    rotation = commands.add_parser("check-rotation")
    for flag in ("--threshold", "--overhead", "--summary"):
        rotation.add_argument(flag, type=_count, required=True)
    rotation.add_argument("--last-compact-sec", type=_since, required=True)
    rotation.add_argument("--margin", type=_count, default=DEFAULT_MARGIN_TOKENS)
    rotation.add_argument("--cooldown-sec", type=_count, default=DEFAULT_COOLDOWN_SEC)
    args = parser.parse_args(argv)

    if args.command == "check-state":
        try:
            reasons = check_state(args.path.read_bytes())
        except (OSError, UnicodeDecodeError) as error:
            print(f"cannot read {args.path}: {error}", file=sys.stderr)
            return 2
    else:
        reasons = check_rotation(
            args.threshold,
            args.overhead,
            args.summary,
            args.last_compact_sec,
            args.margin,
            args.cooldown_sec,
        )
    for reason in reasons:
        print(f"refused: {reason}")
    if not reasons:
        print("allowed")
    return 1 if reasons else 0


if __name__ == "__main__":
    sys.exit(main())
