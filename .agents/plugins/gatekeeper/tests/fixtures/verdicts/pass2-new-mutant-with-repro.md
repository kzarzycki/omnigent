Verifier: codex/sol-6.2/med, pass 2

## Criteria
- Card answer followed by an expired timed wait wakes: run, new integration test passed.
- Older owner message no longer marks subsequent turns owner-driven: run, new two-turn test passed.
- Newer owner message keeps turn end quiet: run, the first turn in the same test passed.
- Direct lead with a due deadline wakes: run, prose and explicit Waits trailer on host passed, cloud trailer failed (F3).
- Quiet after wake reaches the manager for owner-turn leads: run, updated route test passed.

## Standards
The delta narrows one existing route guard and adds two tests. No change to owner_message, direct-idle or turn-end classification. The parser normalizes prose absolute times (including seconds and UTC) and a single explicit Waits: until trailer to the same until prefix. The wait-on command emits that trailer. Mixed trailers have their existing separate set semantics, excluding times; the delta does not change this parser behavior.

## Spec
On 1e78d1e462c709e005cef589e7ae290efefb66df, the PR test file and prior verifier repros plus three timed-wait form probes ran: 12 passed, 1 failed, exit 1. Repeating the repros using the existing CLOUD_RECORD fixture gave 4 passed, 1 failed, exit 1. Commands:
- LOOP_HOST_RUN=placed PYTHONPATH=omnigent/tests uv run pytest -q -n 0 tmp/loop/verify-3717-repro.py omnigent/tests/test_omnigent_owner_deadline_3716.py
- LOOP_HOST_RUN=placed PYTHONPATH=omnigent/tests uv run pytest -q -n 0 tmp/loop/verify-3717-repro.py

The production-only reverse patch for the delta (tmp/loop/verify-3717-pass2-route.patch) kills both new regression tests: running LOOP_HOST_RUN=placed uv run pytest -q -n 0 omnigent/tests/test_omnigent_owner_deadline_3716.py -k 'ordinary_deadline or no_runner or quiet_after' with the old guard returned 2 failed, 1 passed, exit 1. The patch was reversed and the tree is clean.

## Correctness

F1 FIXED: ordinary unknown owner-turn deadline now records rather than nudges; the direct ordinary deadline records too. Prior repro and new test passed.
F2 FIXED: offline direct timed wait now revives the runner; prior integration repro and new test passed.

### F3 (major) omnigent/skills/omnigent-agents/scripts/omnigent_agent.py:12974-12979: A cloud lead's explicit timed wait is erased before the narrowed routing guard
A direct cloud lead finishes with `STILL WORKING: waiting on the build.` and a `Waits: until <valid UTC time>` trailer, exactly what wait-on until emits. wait_of returns the correct until value and overdue emits a :due event. But settle's existing own_run_only/cloud normalization overwrites that wait with unknown, ignoring the explicit trailer. The newly narrowed deadline_open checks this overwritten value, so route records the due event, permanently consuming it instead of waking. The previous guard exempted the due event but still routed on the wrong wait (nudge rather than wake). Preserve an explicitly parsed timed wait through settlement so the wake and the recovery rule see the same wait as overdue.
Origin: regression of 1e78d1e462c709e005cef589e7ae290efefb66df
Breaks: Acceptance A direct lead with a due deadline -> wake.
Repro: LOOP_HOST_RUN=placed PYTHONPATH=omnigent/tests uv run pytest -q -n 0 tmp/loop/verify-3717-repro.py -k cloud-trailer
Observed: deadline:a:1796650593:due: rule: record (the owner drives it directly: they see it in its session). Expected LEAD_WAKE in inbox; inbox empty.
Sibling: host prose timed wait: fine.
Sibling: host explicit wait-on trailer: fine.
Sibling: direct offline timed wait: fine (F2 repro).
Mutant: tmp/loop/verify-3717-pass2-route.patch (reverts narrowing; the existing cloud wait normalization must also be covered by a new test).

After merge: none
Head: 1e78d1e462c709e005cef589e7ae290efefb66df
VERDICT: 0 blocker, 1 major, 0 minor
SATISFIED: no
Risk: low — bounded supervisor routing change, no approval or gate changes.
