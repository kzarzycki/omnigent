Verifier: codex/sol-6.2/med, pass 2

## Criteria

Delta from pass 1 (972261a8) to cff834f0, checked against #3719 and the stacked #3716:

- Direct idle lead past the threshold: one ordinary act event, session and ending in the first line, push-forward instruction. Run: #3719 direct and route tests; passed.
- Owner-driven idle lead past the threshold: same event, even when the answering turn was recorded rather than delivered. Run: #3719 tests and independent repro; passed.
- Under threshold: no idle event. Run: #3580 tests and #3719 under-threshold test; passed.
- New turn starts a new stretch; polls and restarts do not repeat the same event. Run: #3195 and #3719 tests; passed.
- Archive/Snooze/Keep open no longer the default. Run: #3719 text assertions and reviewed the unchanged instruction; passed.
- No owner-driven session left silent: failed, blocked, and previously muted answered turns now reach the manager. Run: independent repro and new parametrized tests; passed.
- #3716: answering turn spends the owner mute for normal routing, card answers do not mute, and due timed waits still wake. Run: #3716 and #2824 tests, including the new cloud timed-wait test; passed.
- Default remains 240 minutes in both supervisor and chief-of-staff config. Run: #3580 default test and chief-of-staff test_values.py; passed.

After merge: none

## Standards

Delta reviewed separately against the standards. No hard violations. The persisted turn identity is a small extension of existing per-lead state and uses the same identity as lead_status.

## Spec

All five Before merge examples pass. The two previously missing paths now deliver manager events with the same push-forward guidance. The ordinary #3716 routing stays intact; the explicit cloud timer trailer fix is in the stacked parent (07abb463).

### Default clarification

Actual remote main was checked with git ls-remote origin refs/heads/main: 170234ede80fe81473b19035684086a105bc68f6, matching origin/main locally. Both that commit and the reviewed head have DIRECT_IDLE_MINUTES = 240.0 in omnigent_agent.py and schema default 240 in chief-of-staff/skills/chief-of-staff/scripts/cos_values.py. Both default tests pass. The 10-minute value is historical (#3195 changelog); #3580 changed it to 240. Explicit CLI/config overrides remain supported; no default change is needed in this PR.

## Correctness

- F1 FIXED. The timeout now includes failed and blocked states. Pass 1 repro with the new state-specific event text passed for both driving modes, both failed and blocked, and the idle/running controls. The state and label mutants were killed.
- F2 FIXED. Settling the answering turn still spends the owner message but retains its assistant turn identity for the idle timeout. A later assistant turn invalidates the eligibility. Pass 1 repro now passes. Marker and eligibility mutants were killed; the independent later-turn assertion also kills the expiry mutant.

### F3 (minor) omnigent/tests/test_omnigent_owner_driven_timeout_3719.py:149-157: Later-turn test does not detect stale timeout eligibility

Origin: new

The production equality check correctly expires the earlier muted turn. Removing just that equality leaves all 20 committed #3719/#3716 tests green, despite the test named test_a_later_turn_ends_the_recorded_turns_timeout. The independent test uses a later USER NEEDED ending and checks the settled event log for absence of direct-idle, rather than relying on a posted-line filter. It passes on the head and fails with the equality removed. Use that assertion/fixture in the committed regression test so a future regression cannot raise an obsolete timeout.

Mutant: tmp/loop/pass2-expiry.patch

Evidence: tmp/loop/verify-3720-pass2-mutations.log (exit 0 survived for expiry); tmp/loop/verify-3720-pass2-expiry.log (exit 1 killed for expiry with independent repro, mutation command exit 0).

## Evidence

- tmp/loop/verify-3720-pass2-tests.log: head-stamped command covering #3719, #3580, #3195, #3716, #2824 and chief-of-staff config; exit 0, 117 passed.
- tmp/loop/verify-3720-pass2-repro.log: head-stamped pass 1 repro with state-specific event labels; exit 0, 9 passed.
- tmp/loop/verify-3720-pass2-mutations.log: six independent patches, five killed and expiry survived; mutation command exit 1. The first two attempts to launch the helper failed to resolve gatekeeper (exit 1 each); a pack-checkout setting resolved the checkout layout.
- tmp/loop/verify-3720-pass2-expiry.log: independent repro with later-turn check, 10 passed on head; expiry mutant killed; mutation command exit 0.
- Runnable repro: tmp/loop/verify-3720-idle-repro-pass2.py.
- Worktree clean after mutations.

Head: cff834f040f7d51bba733223acf132d4f18f955b
VERDICT: 0 blocker, 0 major, 1 minor
SATISFIED: yes
Risk: low — the delta completes the specified manager timeout and preserves the independent timed wake; no gate or permission changes.
