#!/usr/bin/env bash
# Repeated pytest -n 4 runs keep at most one pytest-N dir in TMPDIR and nothing in <checkout>/tmp/.
set -euo pipefail
cd "$(dirname "$0")/../.."
git rev-parse HEAD
echo "acceptance/3127/01-pytest-temp.sh"

external_tmp="$(mktemp -d)"
trap 'rm -rf "$external_tmp"' EXIT

tests=(tests/test_pytest_temp_retention.py tests/test_agent_spawn_env_canary.py)
for _ in 1 2 3; do
  TMPDIR="$external_tmp" uv run --no-sync pytest -n 4 "${tests[@]}" -q -p no:cacheprovider >/dev/null
done

runs=$(find "$external_tmp" -type d -name 'pytest-[0-9]*' | wc -l)
in_checkout=$(find tmp -maxdepth 1 -name 'pytest-of-*' 2>/dev/null | wc -l)
echo "after 3 runs: pytest-N dirs in TMPDIR=$runs; pytest-of-* in checkout tmp/=$in_checkout"
[ "$runs" -le 1 ] && [ "$in_checkout" -eq 0 ]
