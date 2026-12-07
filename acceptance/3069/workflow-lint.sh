#!/usr/bin/env bash
# Acceptance for #3069, Before merge: the fork's server-image workflow passes actionlint and keeps the publish rules
# the spec relies on: the build has no concurrency group (whose queue would drop a pending commit's sha image), nothing
# logs in or pushes on a pull_request, and :mine moves only in one serialized job, on a push to mine, after checking
# that the commit is still mine's head. The PR's own run of the workflow (build and smoke, no push) is the other
# Before merge check. Run: acceptance/3069/workflow-lint.sh   (exit 0: every check held)
set -euo pipefail
root=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
wf="$root/.github/workflows/fork-server-image.yml"
if command -v actionlint >/dev/null; then actionlint "$wf"; else uvx --from actionlint-py actionlint "$wf"; fi
uv run --no-project --with pyyaml python3 - "$wf" <<'PY'
import sys, yaml
wf = yaml.safe_load(open(sys.argv[1]))
jobs = wf['jobs']
assert 'concurrency' not in wf, 'a workflow concurrency group drops pending sha builds'
build, mine = jobs['build'], jobs['mine']
assert 'concurrency' not in build, 'a build concurrency group drops pending sha builds'
for step in build['steps']:
    if step.get('name') in ('Log in to GHCR', 'Push'):
        assert step.get('if') == "github.event_name != 'pull_request'", step
assert mine['needs'] == 'build', mine
assert "github.event_name == 'push'" in mine['if'] and "github.ref == 'refs/heads/mine'" in mine['if'], mine['if']
group = mine['concurrency']['group']
assert group and '${{' not in group and mine['concurrency']['cancel-in-progress'] is False, 'one constant group serializes :mine'
run = next(s['run'] for s in mine['steps'] if s.get('name') == 'Retag')
check, retag = run.index('git ls-remote'), run.index('imagetools create')
assert check < retag and '"$head" != "$GITHUB_SHA"' in run[check:retag], 'the head check must come before the retag'
others = [n for n, j in jobs.items() if n != 'mine' for s in j['steps'] if ':mine' in str(s.get('run', ''))]
assert not others, f':mine is written outside the serialized job: {others}'
print('fork-server-image.yml: publish rules hold')
PY
