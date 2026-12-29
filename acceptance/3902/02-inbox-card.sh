#!/bin/sh
# The Inbox card offers Approve once beside the template when matched, and exact options only when not (issue 3902).
set -e
uv run --no-sync pytest -q -p no:cacheprovider tests/server/test_approval_sudo_templates.py
cd web
exec npx vitest run src/components/blocks/HardApprovalCard.test.tsx
