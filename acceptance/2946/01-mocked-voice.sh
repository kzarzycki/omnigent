#!/bin/sh
# Deterministic server, web and built-SPA checks for the opt-in voice feature.
# Live provider proof is manual: see live_voice.py.
set -eu
uv run --no-sync pytest -q -o addopts='' tests/server/routes/test_voice.py
pnpm --filter web exec vitest run src/components/ComposerTalkButton.test.tsx --maxWorkers=1 --no-file-parallelism
uv run --no-sync pytest -q -o addopts='' tests/browser_ui/chat/test_voice_conversation.py
