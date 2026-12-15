# Loop facts (legacy copy)

The loop's settings are `.agents/loop.yml` and `.gatekeeper.yml` (`checks.affected`); their reasons and the
verifier brief are `.agents/loop.md`. This file stays only because the pack pinned in `apm.yml` (before
`engineering-v0.37.44`) reads the lines below; their values must equal the YAML files'
(`.claude/skills/cloud-dev/legacy-policy-test.py`). Delete it with the pack bump.

Worker model: mid for size/S or smaller

Lead autocompact: 150k

Cloud worker: claude-cloud, gate check:all, env omnigent-dev

Cloud verifier: worker session

Affected tests: mise run check-fast

The loop's policy (`approvals.py`'s settings block) is in `docs/agents/gatekeeper.md` under `## Policy`.
