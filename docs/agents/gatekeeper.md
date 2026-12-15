# Gatekeeper policy (legacy copy)

The policy is `.gatekeeper.yml`; why each setting is set is `.agents/loop.md`, Approvals. This file stays only
because the pack pinned in `apm.yml` (before `engineering-v0.37.44`) reads the block below; its values must equal
`.gatekeeper.yml`'s (`.claude/skills/cloud-dev/legacy-policy-test.py`). Delete it with the pack bump.

## Policy

```yaml
spec:
  auto:
    - paths:   # fork tooling only: the gate, loop settings, agent docs, the fork's own skills
        - mise.toml
        - .agents/loop.md
        - .agents/loop.yml
        - docs/agents/loop.md
        - AGENTS.md
        - CLAUDE.md
        - .claude/skills/cloud-dev/**
        - .claude/skills/fork-sync/**

loop:
  session_field_id: 50381584   # the `Session` issue field's REST id

land:
  queue: mergify
  merge_commit_heads:
    - "sync/*"

timeouts:
  run: 2h

select:
  build_inputs:
    - pyproject.toml
    - uv.lock
    - mise.toml
    - .github/**
  build_inputs_in_queue: floor
```
