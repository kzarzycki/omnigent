#!/bin/sh
# Deterministic store and UI continuity tests for optimistic sends across concurrent turn-end and supervisor arrivals.
set -eu
unset VIRTUAL_ENV
pnpm --filter web exec vitest run src/store/chatStore.test.ts src/components/chat/FullSessionChat.test.tsx --maxWorkers=1 --no-file-parallelism
