"""Select affected Android emulator E2E pytest targets from the git diff.

Usage: python3 affected_android_e2e.py [<base>]
       python3 affected_android_e2e.py --files <path>...

Prints one pytest target per line only when Android shell, WebView bridge, or
mobile voice/media paths changed. Prints nothing on unrelated diffs so
`mise run check-android-e2e` skips cleanly in under a second.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

ANDROID_VOICE_E2E = "tests/android_e2e/test_android_webview_voice_e2e.py"

AFFECTED_PREFIXES = (
    "web/android/",
    "tests/android_e2e/",
)

AFFECTED_FILES = frozenset(
    {
        "web/src/components/ComposerTalkButton.tsx",
        "web/src/lib/nativeBridge.ts",
        "web/src/lib/nativeInsets.ts",
        "omnigent/server/routes/voice.py",
        ".claude/skills/cloud-dev/affected_android_e2e.py",
        ".claude/skills/cloud-dev/run-android-emulator-e2e.sh",
    }
)


def git(*args: str) -> str | None:
    done = subprocess.run(["git", *args], capture_output=True, text=True, check=False)
    return done.stdout if done.returncode == 0 else None


def default_base() -> str | None:
    if base := os.environ.get("GATE_BASE"):
        return base
    out = git("merge-base", "origin/mine", "HEAD")
    return out.strip() if out and out.strip() else None


def changed_files(base: str | None) -> list[str]:
    if not base:
        return []
    out = git("diff", "--name-only", "--no-renames", f"{base}...HEAD")
    if out is None:
        return []
    return [line.strip() for line in out.splitlines() if line.strip()]


def is_affected_path(path: str) -> bool:
    normalized = path.replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    if not normalized or normalized.endswith(".md"):
        return False
    if normalized in AFFECTED_FILES:
        return True
    return any(normalized.startswith(prefix) for prefix in AFFECTED_PREFIXES)


def select_targets(paths: list[str], *, repo_root: Path | None = None) -> list[str]:
    if not any(is_affected_path(path) for path in paths):
        return []
    root = repo_root or Path.cwd()
    # Keep only existing targets when run from a repo checkout; allow synthetic test roots.
    if (root / "tests").exists() and not (root / ANDROID_VOICE_E2E).exists():
        return []
    return [ANDROID_VOICE_E2E]


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "base",
        nargs="?",
        help="Git base ref (default: GATE_BASE or merge-base with origin/mine)",
    )
    parser.add_argument(
        "--files",
        nargs="*",
        help="Explicit list of changed paths instead of git diff",
    )
    args = parser.parse_args(argv)

    paths = (
        list(args.files) if args.files is not None else changed_files(args.base or default_base())
    )
    for target in select_targets(paths):
        print(target)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
