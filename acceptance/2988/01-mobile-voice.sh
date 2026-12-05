#!/bin/sh
# Deterministic mobile & Android WebView checks for Live Voice Conversation (#2988).
set -eu
pnpm --filter web exec vitest run src/components/ComposerTalkButton.test.tsx --maxWorkers=1 --no-file-parallelism
pnpm --filter web exec vitest run src/pages/ChatPage.composer.test.tsx -t "Composer mobile live voice conversation" --maxWorkers=1 --no-file-parallelism
pnpm --filter web exec vitest run src/components/chat/SideChatPane.test.tsx -t "side-chat mobile live voice conversation" --maxWorkers=1 --no-file-parallelism
uv run --no-sync pytest -q -o addopts='' tests/browser_ui/chat/test_voice_conversation.py
