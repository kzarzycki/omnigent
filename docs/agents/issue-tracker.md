Tracker: GitHub (github-tracker's github.md)

# Issue tracker (legacy copy)

The tracker settings are `.gatekeeper.yml`'s `tracker` section. This file stays only because the pack pinned in
`apm.yml` (before `engineering-v0.37.44`) reads the block below; its values must equal `.gatekeeper.yml`'s
(`.claude/skills/cloud-dev/legacy-policy-test.py`). Delete it with the pack bump.

## Settings

```yaml
components:
  area:src: the package under `src/`
  area:tests: the tests under `tests/`
  area:tooling: mise tasks, git hooks, CI workflows and agent configuration
  area:docs: the README and the docs outside `docs/agents/`

# categories:
#   kind:ops: runbooks and alerts.

# labels:
#   customer-reported: filed from a support ticket.

# renames:
#   frontend: area:web

board:
  Intent: Intent
  Needs owner: Needs owner
  Ready: Ready
  Build: Build
  Verify: Verify
  Sign-off: Sign-off
  Done: Done
```

