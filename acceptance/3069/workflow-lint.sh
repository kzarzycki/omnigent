#!/usr/bin/env bash
# Acceptance for #3069, Before merge: the fork's server-image workflow passes actionlint and keeps the publish rules
# the spec relies on: the build has no concurrency group (whose queue would drop a pending commit's sha image), nothing
# logs in or pushes on a pull_request, and :mine moves only in one serialized job, on a push to mine, to the image of
# mine's current head when that image exists (its Retag script runs here against fake git and docker). The PR's own run of the workflow (build and smoke, no push) is the other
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

import os, pathlib, subprocess, tempfile
HEAD, OLD = 'b' * 40, 'a' * 40
IMAGE = 'ghcr.io/kzarzycki/omnigent-server'
def retag(existing, sha):
    """Run Retag with mine at HEAD and images for the tags in `existing`; return the docker calls."""
    with tempfile.TemporaryDirectory() as d:
        d = pathlib.Path(d)
        (d / 'git').write_text(f'#!/bin/sh\nprintf "{HEAD}\\trefs/heads/mine\\n"\n')
        (d / 'docker').write_text('#!/bin/sh\necho "$*" >> "$LOG"\n'
                                  'if [ "$2 $3" = "imagetools inspect" ]; then case " $EXISTING " in *" $4 "*) exit 0;; esac; exit 1; fi\n')
        for f in ('git', 'docker'): (d / f).chmod(0o755)
        log = d / 'log'; log.write_text('')
        env = {**os.environ, 'PATH': f'{d}:{os.environ["PATH"]}', 'LOG': str(log), 'IMAGE': IMAGE, 'GITHUB_SHA': sha,
               'GITHUB_REPOSITORY': 'kzarzycki/omnigent', 'GITHUB_STEP_SUMMARY': str(d / 'summary'),
               'EXISTING': ' '.join(f'{IMAGE}:{t}' for t in existing)}
        subprocess.run(['bash', '-c', run], env=env, check=True, capture_output=True)
        return [c for c in log.read_text().splitlines() if 'imagetools create' in c]
want = [f'buildx imagetools create -t {IMAGE}:mine {IMAGE}:{HEAD}']
assert retag([HEAD, OLD], HEAD) == want, 'the newest run moves :mine to its image'
assert retag([HEAD, OLD], OLD) == want, "an older run still moves :mine to the head's image, never its own"
assert retag([OLD], OLD) == [], "with no image for the head yet, :mine waits for the head's own run"
others = [n for n, j in jobs.items() if n != 'mine' for s in j['steps'] if ':mine' in str(s.get('run', ''))]
assert not others, f':mine is written outside the serialized job: {others}'
print('fork-server-image.yml: publish rules hold')
PY
