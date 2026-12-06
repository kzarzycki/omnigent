#!/bin/sh
# Deterministic checks for Android WebView audio-source fallback, mobile burn-rate layout, and real-media E2E (#3007).
set -eu
pnpm --filter web exec vitest run src/components/ComposerTalkButton.test.tsx src/components/CircuitBreakerBanner.test.tsx --maxWorkers=1 --no-file-parallelism
uv run --no-sync pytest -q -o addopts='' tests/browser_ui/chat/test_voice_conversation.py
