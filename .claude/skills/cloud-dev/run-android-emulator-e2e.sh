#!/usr/bin/env bash
# Affected-only real Android WebView emulator E2E runner.
# Selects targets from the git diff (affected_android_e2e.py) and skips cleanly
# when no Android, WebView, or mobile voice/media paths changed.
# Set ANDROID_E2E_FORCE=1 to force running regardless of git diff.
set -euo pipefail
cd "$(dirname "$0")/../../.."

selector=.claude/skills/cloud-dev/affected_android_e2e.py
if [ "${ANDROID_E2E_FORCE:-}" = "1" ]; then
  targets="tests/android_e2e/test_android_webview_voice_e2e.py"
else
  targets=$(python3 "$selector" "${@}")
fi

if [ -z "$targets" ]; then
  echo "android emulator e2e: no android/webview/media paths affected; skipping"
  exit 0
fi

echo "android emulator e2e: running affected targets:"
printf '  %s\n' "$targets"
set --
while IFS= read -r target; do
  [ -n "$target" ] && set -- "$@" "$target"
done <<< "$targets"

uv run --no-sync pytest -q -s -o addopts='' "$@"
