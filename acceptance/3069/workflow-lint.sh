#!/usr/bin/env bash
# Acceptance for #3069, Before merge: the fork's server-image workflow passes actionlint. The PR's own run of the
# workflow (build and smoke, no push) is the other Before merge check. Run: acceptance/3069/workflow-lint.sh
set -euo pipefail
root=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
wf="$root/.github/workflows/fork-server-image.yml"
if command -v actionlint >/dev/null; then actionlint "$wf"; else uvx --from actionlint-py actionlint "$wf"; fi
