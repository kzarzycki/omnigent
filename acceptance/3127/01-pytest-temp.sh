#!/usr/bin/env bash
# Passing pytest -n 4 runs leave no pytest-N dirs; repeated failing runs keep at most one with only failed tests' temp.
set -euo pipefail
cd "$(dirname "$0")/../.."
git rev-parse HEAD
echo "acceptance/3127/01-pytest-temp.sh"

external_tmp="$(mktemp -d)"
probe_dir="$(mktemp -d)"
trap 'rm -rf "$external_tmp" "$probe_dir"' EXIT

tests=(tests/test_pytest_temp_retention.py tests/test_agent_spawn_env_canary.py)
for _ in 1 2; do
  TMPDIR="$external_tmp" uv run --no-sync pytest -n 4 "${tests[@]}" -q -p no:cacheprovider >/dev/null
done

passing_runs=$(find "$external_tmp" -type d -name 'pytest-[0-9]*' | wc -l)
in_checkout=$(find tmp -maxdepth 1 -name 'pytest-of-*' 2>/dev/null | wc -l)
echo "after 2 passing runs: pytest-N dirs in TMPDIR=$passing_runs; pytest-of-* in checkout tmp/=$in_checkout"
[ "$passing_runs" -eq 0 ] && [ "$in_checkout" -eq 0 ]

cat >"$probe_dir/test_retention_probe.py" <<'PY'
def test_passing_cleans_tmp_path(tmp_path):
    (tmp_path / "marker.txt").write_text("ok")


def test_failing_retains_tmp_path(tmp_path):
    (tmp_path / "marker.txt").write_text("fail")
    assert False
PY

for _ in 1 2; do
  TMPDIR="$external_tmp" uv run --no-sync pytest -c pyproject.toml -n 2 "$probe_dir/test_retention_probe.py" -q -p no:cacheprovider >/dev/null || true
done

failing_runs=$(find "$external_tmp" -type d -name 'pytest-[0-9]*' | wc -l)
kept_passing=$(find "$external_tmp" -type d -name 'test_passing_cleans_tmp_path*' | wc -l)
kept_failing=$(find "$external_tmp" -type d -name 'test_failing_retains_tmp_path*' | wc -l)
echo "after 2 failing runs: pytest-N dirs=$failing_runs; kept passing=$kept_passing; kept failing=$kept_failing"
[ "$failing_runs" -eq 1 ] && [ "$kept_passing" -eq 0 ] && [ "$kept_failing" -eq 1 ]
