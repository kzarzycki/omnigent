#!/usr/bin/env bash
# Two pytest -n 4 runs leave one run's temp under the checkout's tmp/ and nothing in $TMPDIR.
set -euo pipefail
cd "$(dirname "$0")/../.."
git rev-parse HEAD
echo "acceptance/3127/01-pytest-temp.sh"

external_tmp="$(mktemp -d)"
trap 'rm -rf "$external_tmp"' EXIT
rm -rf tmp/pytest-of-*

tests=(tests/test_pytest_temp_root.py tests/test_agent_spawn_env_canary.py)
for _ in 1 2; do
  TMPDIR="$external_tmp" uv run --no-sync pytest -n 4 "${tests[@]}" -q -p no:cacheprovider >/dev/null
done

runs=$(find tmp/pytest-of-*/ -maxdepth 1 -type d -name 'pytest-[0-9]*' | wc -l)
leaked=$(find "$external_tmp" -maxdepth 1 -name 'pytest-of-*' | wc -l)
echo "numbered run dirs under tmp/: $runs; pytest-of-* under external TMPDIR: $leaked"
[ "$runs" -eq 1 ] && [ "$leaked" -eq 0 ]
