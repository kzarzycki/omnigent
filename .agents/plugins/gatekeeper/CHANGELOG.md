# Changelog

## Unreleased

New entries are files in [changelog.d/](changelog.d/), one per issue, until a release moves
them here.

## 0.37.67 - 2026-12-15

- `host.heavy_wrapper` in `~/.agents/loop.local.yml` now takes the host gate slot's place: `none` runs every heavy step directly with no slot and no slot folder (a pod or a VM of its own), and a command prefix runs each heavy step as `<prefix> <command>` with no slot, where before it ran under the prefix and the slot both; a host that relied on both sets a slice-wide limit in its wrapper or leaves the key unset. A prefix whose command is missing prints one line and the step runs unwrapped under the normal host slot settings; otherwise the prefix is never probed (no more `<prefix> true`) and its exit is the step's, so a busy or refusing wrapper never lets the step run, and one that can't be started is refused; a value off its form (blank, not a string, an unclosed quote) is refused naming the file. Unset, and `GATE_SLOTS=off`, behave as before. The slot folder is `${XDG_CACHE_HOME:-~/.cache}/gatekeeper/` (was `engineering-loop/`): a host running two pack releases at once keeps two slot sets until both are on this one. The gatekeeper skill's docs and scripts no longer name the loop's skill, save `land`'s cloud setup `env-sync` call (#4239).
- A heavy step whose throttling `host.heavy_wrapper` owns carries `GATE_SLOTS=off`, and the template's `gate-slot` runs its command with no lock and no slot folder under `GATE_SLOTS=off`; `host.heavy_wrapper` also refuses `''`, `'' --flag` and a NUL byte (#4239).
- gatekeeper: `check session` and `check merge` (and `land`) fail closed on tracking for a loop PR: a body with no `Impl:` line is refused, and every closing issue needs an active claim record (`Assigned:` or `Handover:`, not released) and an assignee, the PR an assignee; a bot PR the policy exempts, an exact revert and a mechanical pack bump are left alone, and an `outside()` PR under `loop.required: false` keeps exit 4. With `loop.session_required: true` (new, the one switch that requires a session URL; `loop.session_field_id` only names where a session link is written, so a run with no session URL still claims) it also needs `Session: <url>` on `Impl:`, a matching `Owner:` record on the PR and each issue's `Session` field populated (read over REST `issue_field_values`). `claim()` (`check build <pr>`) now records `Assigned:` and sets the `Session` field on an issue already assigned, and fails `check build` when a record, assignee or the configured `Session` field write is refused; `approve spec`, `check build --issue` and `lint-issue` still never write the field. `session_link()` reads `LOOP_SESSION_URL`, then `OMNIGENT_SESSION_URL`, then `OMNIGENT_SESSION_LINK`, and no longer falls back to `OMNIGENT_RUNNER_PRIMARY_SESSION_ID`. `check build|merge|session --json` print one JSON document with the verb's exit code (#4287). Review fixes: a claim repairs missing assignees and the `Session` field on retry, and with `loop.session_required: true` refuses without a link before writing; a claim over an assignment the account held says `Preassigned:`, which release keeps; `--json` serializes a forge read error; the active lead after a `Handover:` is the owner, and the field; the `Impl:` signature must be `<harness>/<model>/<effort>`, and with `loop.session_required: true` it must also carry one validated `Session:` token; only a verified exact revert is exempt.
  Pass-2 fixes: `check build|merge|session --json` holds its whole preflight (`one_repo`, policy and PR lookups, `SystemExit`) in the one JSON boundary; an early `claim` over an assigned issue says `Preassigned: yes`, and `release` reads only the active claim epoch; a released `Handover:` is no lead; one `valid_session_url` reads every session link, and no active lead is a gap.
  Pass-3 fixes: every closing issue of an open PR needs its claim, assignee and field (only a merged PR's closed issues are skipped); `check build` records the loop's own assignment after an early claim (`By: loop`), so `release` keeps a person who assigned themselves; `session_link` skips a link `valid_session_url` rejects.
  Pass-5 fixes: `check session` no longer swallows a refused base policy (it refuses, as `build` and `merge` do); a refused second claim record after an early claim leaves the issue and PR unassigned.
- `land`'s post-merge `env-sync` check now honors `cloud.setup_script: null` / `none` opt-out, skips suggesting `--apply` when the base branch's setup script is marked incubating, and preserves multi-line unified diff output from `env-sync` (#4309).
- `push_record` refuses when this copy's record names (`RECORD_REF`, `RECORD_BRANCH`) differ from the gatekeeper in `origin/main`'s tree, so an older preinstalled copy fails closed instead of writing a record main's `gate-record` never reads (#4329).
- `approve spec` (and `approve plan`) on an issue that already carries its `approved:<point>` label takes the label off and adds it again, so a re-approval after an edit dates it anew instead of leaving the old label event; a claim held by another session never blocked `record approval`, and a test now pins that (#4330).
- `affected-tests --base <rev>` selects and records against the merge base of `<rev>` and HEAD, so a record gated after main moved is the one `queue-select` reads under the PR's branch point, and the queue no longer runs the whole tier for it. `rerun-tests` keeps the red run's own base for its fix comparison and reruns a fix against the red SHA itself, so a history rewrite that restored a failed test's file no longer drops that test. When `queue-select` finds no record but origin holds one on the head's tree under another key, it names both keys (#4334).
- `land --wait` on a PR already in GitHub's merge queue now waits until the PR merges or leaves the queue and exits with that result, instead of exiting 0 at once ([#4335](https://github.com/kzarzycki/agent-skills/issues/4335)).
- `affected-tests --record` and `local-ci --record` exit 0 when origin's record branch already holds the same tree, parent, description and env, saying so; a branch holding anything else is still refused (#4336).
- `gate-record <head>` with no command reads the narrowed record the selector picks under `checks.affected`, and prints the exact `gate-record <head> -- <command>` it read, instead of defaulting to the whole gate (#4338).
- `queue-select` refuses (exit 1, `ERROR:` lines and a `::error` annotation) when origin's record could not be read, instead of falling back to the whole-tier floor; a PR with no record still runs its floor (#4340).
- `bot.pack-bump`'s fallback (`pin_target`, `deployed_is_tag`) reads every package of the pack the lock resolves at the pinned commit, so skills deployed through transitive packages (`loop`, `gatekeeper`, `omnigent`) qualify (#4347).
- `gatekeeper.py check policy` reads only the base's `.gatekeeper.yml`, as every loop step does, and exits 1 with the refusal `land` would print (a legacy Markdown policy layout, a value off this pack's schema), so a session can learn at its start that its pack can't gate the repo ([#4364](https://github.com/kzarzycki/agent-skills/issues/4364)).
- `.gatekeeper.yml`'s reader no longer raises `UnboundLocalError` on an unknown section: the `bot.<login>.waive` check's local variable shadowed `unknown()` (#4374). The narrowed-gate and rerun tests now expect #4334's merge-base selection, which turned main red.

## 0.37.66 - 2026-12-14

- No changes in this package; bumped in lockstep.

## 0.37.65 - 2026-12-14

- No changes in this package; bumped in lockstep.

## 0.37.64 - 2026-12-14

- gatekeeper: accept `-dev` and legacy `-next` suffixes in `PACK_TAG` so `pin_target()` and `bot.pack-bump` match `-dev`/`-next` engineering pack bumps autonomously (#4275).

## 0.37.63 - 2026-12-14

- No changes in this package; bumped in lockstep.

## 0.37.62 - 2026-12-14

- `.gatekeeper.yml` `practice.test`: accept a swappable testing skill name (or `none`) or a non-empty list of skill names, and add a light `check setup` check verifying PR CI workflows keep the deterministic `pr` PBT profile when a property-based testing skill is configured (#4225).

## 0.37.61 - 2026-12-14

- No changes in this package; bumped in lockstep.

## 0.37.60 - 2026-12-14

- No changes in this package; bumped in lockstep.

## 0.37.59 - 2026-12-14

- gatekeeper: switch `.github/workflows/loop-refs.yml` to `schedule` + `workflow_dispatch` sweeping `loop-gate/*`, `loop-event/*`, and `claude/loop-event/*` from the default branch (preserving `LOOP_RERUN` branches), and best-effort delete leftover fallback branches in `events.py` `emit()` after a successful ref push (#3712).
- gatekeeper: ship `loop-refs.yml` in the gatekeeper skill (preserving independent-rerun record branches whose `Env:` line sets `LOOP_RERUN`) and warn in `check setup` when a GitHub repo has no workflow moving cloud `loop-gate/` and `loop-event/` branches to `refs/loop/` (#4152).
- Add opt-in `land.auto_land` policy key (default `false`), `gatekeeper.py auto-land <pr> [--dry-run]` CLI verb, and shipped `auto-land.yml` GitHub Actions workflow template for forge-side squash-merging of verified `merge: gates` PRs pinned to their head SHA (#4200).

## 0.37.58 - 2026-12-14

- Default `gatekeeper.py land <pr>...` to landing only the named PR(s) (equivalent to `--only`), keep `--only` backward-compatible, add `--all` for batch-landing with named PRs, and document `merge: gates` as standing repo policy authorization (#4199).

## 0.37.57 - 2026-12-14

- gatekeeper: export `GATE_JOBS` (`max(1, cores // gate_slots())`) in `run_heavy()` whenever a heavy slot is held (`affected-tests`, `local-ci`, `heavy`, `shards`, `non_product_run`, `mutate.py`) unless a positive integer `GATE_JOBS` is already set; leaves `GATE_JOBS` untouched when heavy slots are disabled (`GATE_SLOTS=off`) (#4175).
- gatekeeper: fail closed in `policy_file()` and `check setup` when legacy `docs/agents/gatekeeper.md` or `docs/agents/loop.md` exists without `.gatekeeper.yml`, naming the migration path in `policy.md` (#4188).

## 0.37.56 - 2026-12-14

- `durations --check` judges only a project's fast tests: a test the durations log names on a `budget-exempt <node id>` line, which the project's runner writes, is still listed among the slowest but is over neither `timeouts.test_budget` nor its file's `timeouts.file_budget`. `durations --record` writes those tests and their seconds to `<out stem>.exempt.json`, which `--check` reads with or without `--tests`, and writes its two files as before (#4087).

## 0.37.55 - 2026-12-14

- Make `drop_records()` fail closed when `origin/<default_branch>` inputs cannot be read, and enforce the full inputs-keyed retention contract: keep the newest non-rerun record per `(step, inputs_key)` for 30 days, exclude rerun records, and prune superseded duplicates and expired records (#4176).

## 0.37.54 - 2026-12-14

- No changes in this package; bumped in lockstep.

## 0.37.53 - 2026-12-14

- No changes in this package; bumped in lockstep.

## 0.37.52 - 2026-12-14

- gatekeeper: `drop_records()` preserves origin pass records whose `Inputs:` key still matches a `checks.steps` declared `paths` key on the default branch or an open PR, and prunes them once those declared inputs change (#4162).

## 0.37.51 - 2026-12-14

- gatekeeper: `pipeline_down()` ignores jobs with `conclusion == "skipped"` (which have no steps by design) so an ordinary red run with skipped downstream jobs is not reported as pipeline down (#4135).

## 0.37.50 - 2026-12-13

- No changes in this package; bumped in lockstep.

## 0.37.49 - 2026-12-13

- No changes in this package; bumped in lockstep.

## 0.37.48 - 2026-12-13

- gatekeeper: `red_base` warns on a base push run whose jobs show the pipeline down instead of refusing, leaving hard merge blocking to the PR's own required checks, merge queue, local gate pass, and independent rerun (#4092).

## 0.37.47 - 2026-12-10

- No changes in this package; bumped in lockstep.

## 0.37.46 - 2026-12-10

- `gate-record`, `land` and `check merge` ask a `gate_steps` step's `select` directly against `skip_base` when neither a pass nor a skip record exists (counting exit 10 as not needed, keeping the refusal on any other exit, an `unkeyed` step, or no skip base) (#4099).

## 0.37.45 - 2026-12-09

- gatekeeper: a host's capabilities and `placement: auto|manual` come from Omnigent's generic host rows (`GET /v1/hosts`, through `omnigent_agent.py hosts --json`, or the file `LOOP_HOSTS_JSON` names) when running with Omnigent, else from the `host:` map of `~/.agents/loop.local.yml`, which also holds `name`, `max_load`, `min_available_mb`, `max_swap_used_mb`, `load_wait_seconds` and `heavy_wrapper`; `land.needs` fails closed naming the missing capability, the host and its source, `match-hosts` never picks an offline, manual or `orchestration` host, a plain capability such as `orchestration` is accepted, `heavy` refuses on a host with the `orchestration` capability, and `${XDG_CONFIG_HOME:-~/.config}/engineering-loop/host` (with its `offers*` keys, `orchestration_host` and `max_load_1m`) is no longer read; `loop.gate_exclude_hosts` is refused, pointing to `placement: manual` or the `orchestration` capability (#4040).

## 0.37.44 - 2026-12-09

- The policy is `.gatekeeper.yml` at the repo root, pure YAML 1.2 (only `true`/`false` are booleans), read whole from `origin/<base>`: `docs/agents/gatekeeper.md`'s `## Policy` block, `docs/agents/issue-tracker.md`'s `## Settings` block and `docs/agents/loop.md` are no longer read. Its `checks:` section holds the repo's check commands (`gate`, `steps`, `machine_exit`, `required`, `affected`, `report`, `cost`, `acceptance`, `gate_base`, `wall_clock_variable`; `loop.gate`, `loop.gate_steps`, `loop.machine_exit` and `loop.required_checks` are refused there, naming their `checks:` key), its `tracker:` section the tracker's `components`, `categories`, `labels`, `renames` and `board`; `check_setting` is the one reader of the checks. The opt-out `Gate: full` is gone: without `checks.affected` every gate runs the full check. `local-ci` and `affected-tests` alone read the working tree's `.gatekeeper.yml` where `origin/<base>` has none yet (the PR that adds it), saying so once; every merge-judging command keeps the base's. The cloud setup script is `.agents/scripts/cloud-setup.sh` unless the base's `.agents/loop.yml` names `cloud.setup_script`. `loop-migrate`, the `## Loop settings` block and every `Key: value` line reader (`Affected tests:`, `Test report:`, `Gate cost:`, `Cloud setup script:` ...) are deleted; `acceptance.py` reads `checks.acceptance.budget` (#4039).

## 0.37.43 - 2026-12-09

- `gate_steps` with one step beside `on_demand` steps keeps loop.md's `Affected tests:` narrowing: `affected-tests --record` records the narrowed run in that step's place, and `land` and `queue-select` reuse it, so a PR's tests run once, on its head; a `gate_steps` with two or more steps that are not `on_demand` can't narrow, and `check setup` and `check build` now say so in one line (#4060). A `where: host` step's narrowed run in a cloud session is left for a host, as any `host` step is, instead of failing (#4064).
- `queue-select` reads a PR's record on a squash merge queue too: the queue's one-parent commit is the PR its subject ends `(#<n>)` with, and the record counts only when that PR's head (`refs/pull/<n>/head`) merged onto the commit's parent gives the commit's tree; a rebase queue's batch still runs its affected tests whole, and `queue-select` says why (#4060).

## 0.37.42 - 2026-12-09

- `verifier.same_family: when_unavailable` reads the verdict's `Harnesses:` record (the launcher's `<report>.harnesses`: each candidate of the loop config's `agents.verifier`, harness and `fallback`, as `<harness>[/<model>]` with its availability) in place of the `Routes:` record and the host config's `verifier_routes` / `verifier_routes_off`, which are no longer read: a same-family verdict lands only when exactly one candidate is `selected`, on the verdict's own harness, and every candidate of another (or an unknown) model family, at least one of them, was `unavailable` (a record of the author's family alone is refused), `agy/gemini-*` being Gemini's family. `VERIFIER_ROUTES`, `route_for_family` and the `agy`/`antigravity` → `gemini` mapping are gone; `gemini` stays the model family `kin()` reads (#4038).

## 0.37.41 - 2026-12-09

- No changes in this package; bumped in lockstep.

## 0.37.40 - 2026-12-09

- gatekeeper: `gatekeeper.py` loads the shared `_installed.py` from its own folder instead of its inline resolver: a sibling skill comes from the tree it runs from (a checkout's own included), else Claude Code's cache; the fixed user-level paths (#2664), `skips_checkout` and the "counts only with" note on a "not installed" line are gone (#4021)

## 0.37.39 - 2026-12-09

- No changes in this package; bumped in lockstep.

## 0.37.38 - 2026-12-09

- gatekeeper: `approvals.py write-pending N [N ...]` writes the `gate` status and verifier events of the named PRs only, one PR read each, and the 403 hint names the form with the PR; with no number it walks every open PR from the open-PR list alone, with no extra read per PR (#3965)

## 0.37.37 - 2026-12-09

- No changes in this package; bumped in lockstep.

## 0.37.36 - 2026-12-09

- No changes in this package; bumped in lockstep.

## 0.37.35 - 2026-12-09

- No changes in this package; bumped in lockstep.

## 0.37.34 - 2026-12-09

- No changes in this package; bumped in lockstep.

## 0.37.33 - 2026-12-09

- A script that needs another package's skill and finds none, run from a git checkout of the pack, now says the checkout counts only with `AGENT_SKILLS_CHECKOUT=1`. Before, it said to install the package that ships the skill, though the skill sat beside it and only the checkout rule (#2485) had skipped it (#3600).

## 0.37.32 - 2026-12-09

- `approve spec` and `approve plan` under Omnigent add the recording session's `Session:` link to the record, as a claim does (#3970)

## 0.37.31 - 2026-12-09

- Gatekeeper tests: one left at the repository root reads the fixture project's policy, never this repo's live `docs/agents/gatekeeper.md`, so an edit to it no longer breaks them (#3990).

## 0.37.30 - 2026-12-09

- No changes in this package; bumped in lockstep.

## 0.37.29 - 2026-12-09

- No changes in this package; bumped in lockstep.

## 0.37.28 - 2026-12-09

- No changes in this package; bumped in lockstep.

## 0.37.27 - 2026-12-09

- No changes in this package; bumped in lockstep.

## 0.37.26 - 2026-12-08

- No changes in this package; bumped in lockstep.

## 0.37.25 - 2026-12-08

- `check build` names the GitHub rate limit, with its reset time, when the read of an issue author's write permission or of the account running the loop went unanswered for it, instead of saying the author "can't write to the repo" or "the forge names none"; it still refuses. The forge port gains `throttle(login=None)` (#3953).

## 0.37.24 - 2026-12-08

- `approve spec` and `check build` (a PR's linked issues, and `--issue <n>` before the PR) lint each spec with `issue_lint.py` at the `spec` stage under the base policy's `issue_lint.mode`: `off` (the default) runs nothing, `warn` prints each finding on stderr and passes, `enforce` refuses on each error naming its rule and fix, `approve spec` posting nothing and adding no label. An issue created before `issue_lint.since`, compared as instants in UTC, passes with a one-line notice (one with no creation date is linted, and a `since` that is no date grandfathers nothing); `wayfinder:*`, `exempt_kinds` and `exempt_labels` pass silently. `check setup` refuses an `issue_lint.since` that is no ISO 8601 date, and, where the tracker is GitHub, `.github/ISSUE_TEMPLATE/` exists and github-tracker's `issue_forms.py` is installed, reports its `--check` drift as a problem; any of those absent, it skips the check. `issue_lint.py`'s check target also reads `**Check**:`, the colon outside the bold (#3929).

## 0.37.23 - 2026-12-08

- No changes in this package; bumped in lockstep.

## 0.37.22 - 2026-12-08

- `gatekeeper.py lint-issue` lints an issue or its spec with the new tracker-agnostic `scripts/issue_lint.py`: hygiene (the deny list, local paths and private hosts in a public repo's issue, placeholders), labels, a title and a body, and the size-tiered canonical spec (`Problem`, `Solution`, `Acceptance` with `Before merge` checks and `After merge`, `Out of Scope`, plus `Implementation Decisions` and `Testing Decisions` at `size:M` and `size:L`). `--json` prints the Stage 2 verifier's payload, its `spec_sha256` the digest `approve spec` names the spec by; `--post-comment` keeps one sticky `<!-- issue-lint -->` comment, edited through the tracker port's new `edit_comment` operation. gatekeeper.md takes an `issue_lint` section (`mode` defaults to `off`; no gate point reads it yet) (#3928).
- The gate's `## Spec` comment lookup (`headed`) also skips a `> 🤖 AI` banner with words after it and reads CRLF as LF, through the linter's `issue_lint.first_line`, so `lint-issue` and `approve spec` always pick the same spec; `ROW` and `SIGNOFF` are now `issue_lint.py`'s (#3928).

## 0.37.21 - 2026-12-08

- No changes in this package; bumped in lockstep.

## 0.37.20 - 2026-12-08

- gatekeeper: every line `land` prints about a candidate PR names that PR (`PR #8: the PR names no issue …`), since `land` judges every open PR into the base and another PR's gap read as one on the PR being landed (#3834).
- gatekeeper: `job.py`'s guardian no longer leaves SIGTERM ignored in the job it starts: an ignored signal survives exec, so every job, and every test it ran, ignored SIGTERM, and a terminate never stopped it (#3867)

## 0.37.19 - 2026-12-08

- No changes in this package; bumped in lockstep.

## 0.37.18 - 2026-12-08

- No changes in this package; bumped in lockstep.

## 0.37.17 - 2026-12-08

- No changes in this package; bumped in lockstep.

## 0.37.16 - 2026-12-08

- gatekeeper: `apm.yml` lists `antigravity` in `targets:`, so a project that targets only Antigravity gets its skills in `.agents/skills/` (#3764)

## 0.37.15 - 2026-12-08

- No changes in this package; bumped in lockstep.

## 0.37.14 - 2026-12-08

- No changes in this package; bumped in lockstep.

## 0.37.13 - 2026-12-08

- `land --wait` runs its next round at the poll that sees every watched head's required checks turn green, instead of after the 5–9 minute nap, and at the first poll when they turned green while the round ran; a line it says again between rounds is stamped `[as read at HH:MM:SSZ]`, so a repeat no longer reads as a fresh read (#3839).

## 0.37.12 - 2026-12-08

- `check build` installs the git hooks a checkout lacks (or warns naming the install command), and `check-fast` now covers the changelog and whitespace checks of `lint-changed`.

## 0.37.11 - 2026-12-08

- No changes in this package; bumped in lockstep.

## 0.37.10 - 2026-12-08

- No changes in this package; bumped in lockstep.

## 0.37.9 - 2026-12-08

- Each skill's `scripts/` ships a `.gitignore` holding `__pycache__/` in place of the `__pycache__` marker file, which apm 0.39 no longer deploys into a skill: the bytecode a script run or an import writes into an installed skill stays out of the consumer's `git status`, and apm leaves it out of the lock (#428). `gatekeeper.py` sets `sys.dont_write_bytecode` before it loads its sibling modules, so a gatekeeper run writes bytecode for none of them (#3786).

## 0.37.8 - 2026-12-08

- No changes in this package; bumped in lockstep.

## 0.37.7 - 2026-12-08

- No changes in this package; bumped in lockstep.

## 0.37.6 - 2026-12-08

- No changes in this package; bumped in lockstep.

## 0.37.5 - 2026-12-08

- No changes in this package; bumped in lockstep.

## 0.37.4 - 2026-12-08

- No changes in this package; bumped in lockstep.

## 0.37.3 - 2026-12-08

- No changes in this package; bumped in lockstep.

## 0.37.2 - 2026-12-08

- `approvals.py local-ci --record` now exits 1 when pushing the gate record to origin fails, instead of exiting 0 with only a printed note; the record stays in the clone. The explicit local-only route, `--rerun --no-push`, still succeeds without pushing (#3783).

## 0.37.1 - 2026-12-08

- No changes in this package; bumped in lockstep.

## 0.37.0 - 2026-12-08

- No changes in this package; bumped in lockstep.

## 0.36.70 - 2026-12-08

- `gatekeeper`: a heavy step (`approvals.py heavy`, `affected-tests`, a `local-ci` step) takes the lead's `LOOP_HEAVY_LOCK` itself when the variable is set, so a host worker no longer wraps its runs in a `perl` flock. Its wait says so every 60 s and beats the gate event, as a slot wait does; a child the step starts never inherits the lock, even from an environment built before the step took it; and a process's every heavy step takes it, not only its first.

## 0.36.69 - 2026-12-07

- gatekeeper: a `gate_steps` step may name `select`, a selector run from the head's merge base; a step it doesn't pick gets a skip record, keyed by the tree, that base and the setting, which `land` counts as the step's pass, so a docs-only head needs no build of a step that doesn't read docs; `check merge` lists each step `land` needs and which has no record (#3745)

## 0.36.68 - 2026-12-07

- gatekeeper: `verdict` stays strict on a delta pass's new mutant, and its refusal now names the field to write (`Caught by: repro|test|acceptance|proof`, or the mutant as a path or name alone on the previous pass's `Mutants:` line) so the verifier rewrites its own report (#3725)

## 0.36.67 - 2026-12-07

- No changes in this package; bumped in lockstep.

## 0.36.66 - 2026-12-07

- No changes in this package; bumped in lockstep.

## 0.36.65 - 2026-12-07

- No changes in this package; bumped in lockstep.

## 0.36.64 - 2026-12-07

- No changes in this package; bumped in lockstep.

## 0.36.63 - 2026-12-06

- No changes in this package; bumped in lockstep.

## 0.36.62 - 2026-12-06

- No changes in this package; bumped in lockstep.

## 0.36.61 - 2026-12-06

- `gatekeeper.py`: support `--withdraw` on `approve spec` and `approve plan`, posting a `Withdrawn: <point>` record that supersedes earlier approvals (and closed spec-only findings), removing `approved:<point>`, and restoring `needs-owner` (#3639).

## 0.36.60 - 2026-12-06

- `gatekeeper`: preserve existing spec approvals when trailing `Before merge:` / `After merge:` test-file checklists are appended to an approved spec, while still invalidating approval on prose edits, non-checklist additions, or edits to owner-approved checklist items (#3613).
- `gatekeeper.py`: resolve `kin()` from the model word for multi-family harnesses such as `agy` (`agy/gemini-...` -> `gemini`, `agy/claude-...` -> `claude`, unknown or missing model -> `unknown`), so independent-family checks and route mapping treat agy-hosted models by their actual family (#3618).

## 0.36.59 - 2026-12-05

- No changes in this package; bumped in lockstep.

## 0.36.58 - 2026-12-05

Harmonize `Caught by:` parsing across `_reproduced_finding` and `verifier_metrics` (`test` source, leading-token detail matching, backtick handling, and lowercase/semicolon test coverage) (#3627).

## 0.36.57 - 2026-12-05

- `gatekeeper.py`: print the blocking run's arguments, pid, and `kill -- -<pid>` stop command when `local-ci` waits behind or follows a live detached run, key `--step` detached runs by `(head, steps)` so a hung step does not block other steps, and treat zombie processes as dead in `since()` (#3620).

## 0.36.56 - 2026-12-05

- No changes in this package; bumped in lockstep.

## 0.36.55 - 2026-12-05

- No changes in this package; bumped in lockstep.

## 0.36.54 - 2026-12-05

- gatekeeper: update `policy.md`'s `bot.<login>` row to document multi-pack `kzarzycki/agent-skills/<pack>` bumps (including `-dev` and legacy `-next` tags) and `exempting()`'s `pin_target` path (#3601).

## 0.36.53 - 2026-12-05

- No changes in this package; bumped in lockstep.

## 0.36.52 - 2026-12-05

- `gatekeeper`: `catch_up` carries a stacked PR's verdict across a clean rebase onto the base after its dependency squash-lands (including when the dependency contained merge commits of the base), once `git merge-tree` proves the dependency's changes are already absorbed into the new base and `git range-diff` marks every PR commit above it unchanged (#3614).

## 0.36.51 - 2026-12-05

- No changes in this package; bumped in lockstep.

## 0.36.50 - 2026-12-05

- `gatekeeper`: allow a delta-pass `(major)` or `(blocker)` finding with an unlisted `Mutant:` line when its unfenced body declares a failing-test or concrete-reproduction `Caught by:` source (`repro`, `test`, `acceptance`, `proof`), keeping the `"a new survivor is a minor"` refusal for un-reproduced mutation survivors (#3616).

## 0.36.49 - 2026-12-05

- No changes in this package; bumped in lockstep.

## 0.36.48 - 2026-12-03

- `claim` on a closed issue writes no `Assigned:` record and says the issue is closed (#2591).

## 0.36.47 - 2026-12-03

- No changes in this package; bumped in lockstep.

## 0.36.46 - 2026-12-03

- No changes in this package; bumped in lockstep.

## 0.36.45 - 2026-12-03

- gatekeeper: a removed policy key, section or value now warns on the base and is refused only by `check setup` on the working tree (#3428). Every loop step reads `origin/<base>`'s policy, so a PR that bumps the pins and deletes a removed key (such as `loop.delegate`) failed every step until it merged. Now each such read drops the key or section, or reads the value as its replacement (`levels.<level>.spec|merge: owner` as `approval`), with one `ignored: <file>'s `<key>` is gone (#<issue>): <fix>` line on stderr per run; `check setup` reads the working tree's policy strictly and exits 1 naming any removed key or value there, whatever the base sets, and still lists the base's other refusals (no block, off schema). The 0.36.8 note that a consumer deletes the #3181 keys "in the same PR that bumps its pins" now holds, and so does every later removal: none needs a two-step adoption. `affected-tests`' run budget and `omnigent_agent.py wait-for`'s gate stall limit now keep `timeouts.run` on a policy that still sets a removed key, where they fell back to the default.

## 0.36.44 - 2026-12-03

- No changes in this package; bumped in lockstep.

## 0.36.43 - 2026-12-03

- No changes in this package; bumped in lockstep.

## 0.36.42 - 2026-12-03

- `check merge` and `land` run from a PR's own checkout now say why they refuse and how to fix it: run from a clean checkout of `origin/<base>`, with the `git fetch` and `git checkout --detach` command (#2923).

## 0.36.41 - 2026-12-03

- Add `--breakdown` and `--json` to `scripts/verifier_metrics.py` for verifier ROI (addressed blockers/majors per verified PR), severity, pass-by-pass, pass-2+ `Origin:` (`missed`/`regression`/`repeat`/`new`), and detection-source (`review`/`repro`/`mutation`/`acceptance`/`proof`) metrics (#3521).

## 0.36.40 - 2026-12-03

- No changes in this package; bumped in lockstep.

## 0.36.39 - 2026-12-03

- No changes in this package; bumped in lockstep.

## 0.36.38 - 2026-12-03

- No changes in this package; bumped in lockstep.

## 0.36.37 - 2026-12-03

- No changes in this package; bumped in lockstep.

## 0.36.36 - 2026-12-03

- No changes in this package; bumped in lockstep.

## 0.36.35 - 2026-12-03

- The pack's selector (`tools/affected_tests.py`) now selects the tests that import a changed script, directly or through other files of the repo (read from the AST), where the name match decides. A drift test that builds an app from its routes was skipped when only a route or schema module changed (#3262).

## 0.36.34 - 2026-12-03

- No changes in this package; bumped in lockstep.

## 0.36.33 - 2026-12-03

- The default branch is what origin says its HEAD is now (`git ls-remote --symref`), and the clone's recorded `origin/HEAD` answers only when origin can't be reached: `git fetch` never moves the recorded one, so a clone made while the default was another branch read the policy, `local-ci`'s base, `check build`'s changed files and the `forge_remote` setting from that branch. One lookup, `events.default_branch`, serves them all and asks origin once per run (#3197).
- `mechanical()`'s docstring names the `-dev` pre-release refs, after their rename from `-next` (#3197).

## 0.36.32 - 2026-12-02

- No changes in this package; bumped in lockstep.

## 0.36.31 - 2026-12-02

- `scripts/acceptance.py <issue>` skips a `# acceptance: live` check as `--all` does, unless `--live` asks for it, so a spec's run before its change merges is not red for a check that needs the merged change (#3397).

## 0.36.30 - 2026-12-02

- `land` runs the loop's `env-sync` after a landing whose diff touches the cloud setup script (`.claude/claude-cloud-setup.sh`, or loop.md's `Cloud setup script:` line) and prints the stale line with its apply command; a diff that leaves the script alone makes no environment call, and a failed check never fails the landing (#989).
- `local-ci --record --place` runs the gate on the Placement host with a free slot and the lowest load, as `omnigent_agent.py gate-host` picks it, and says in one line where it ran or why it stayed; the policy's `loop.gate_exclude_hosts` are never chosen, and a held gate slot now names its holder's pid in its lock file (#1139). `land` takes no `--place`: it runs no gate (the verifier's record on each head is its proof), so it has none to place.
- gatekeeper: `scripts/verifier_metrics.py` (`verifier-metrics <owner/repo>... --since <date> [--days N]`) prints, per verifier family and tier, the findings by resolution (`ADDRESSED`, `WONT_FIX`, `INVALID`), the `INVALID` share, reverts after a satisfied verdict on the PR's final head and passes per landed PR, read-only from GitHub. The lead's and worker's thread replies now start with the reason word, which the report reads. The replay set of past bad changes stays open (#1252).
- `durations --record` takes `--tests-out` for each test's time beside each file's, and `durations --check <durations.json> [--tests <file>]` lists the slowest files and tests and fails, naming the file, test, time and budget, for each one over `timeouts.file_budget` or `timeouts.test_budget`; both keys are optional in the policy's `timeouts` (#1400).
- `forge_remote` asks git for the remotes alone when the checkout has only `origin` (or none), since every rule ends in `origin` there: one git call instead of six, which halves the git calls of a `land` (#1400).
- loop.md's lines that scripts read move into one fenced `yaml` block under `## Loop settings` (`affected_tests`, `test_report`, `gate`, `gate_base`, `gate_cost`, `wall_clock_variable`, `acceptance`, `cloud_worker`, `placement`, `lead_autocompact`, `tools`, `verifier_session`, `orchestration_backend`), read by one loader, `loop_setting`, on the policy block's parser: an unknown key or a wrong type is refused naming the key, and a key set in the block and as its old line is refused. A loop.md with no block reads its lines as before. `approvals.py loop-migrate [<loop.md>] [--write]` writes the block from the old lines; policy.md, Loop settings, documents every key. `acceptance.py` reads its budget through the loader and now declares PyYAML (#2830). A second `yaml` block under `## Loop settings` is refused, naming it (#2830).
- A pack bump to a `-dev` tag skips the spec gate as a `-next` one does: `-dev` is the dev line's new suffix, and the old `-next` tags stay accepted (#3334).
- No changes in this package; bumped in lockstep.

## 0.36.29 - 2026-12-02

- No changes in this package; bumped in lockstep.

## 0.36.28 - 2026-12-02

- No changes in this package; bumped in lockstep.

## 0.36.27 - 2026-12-02

- `land --wait` on a base whose ruleset requires GitHub's merge queue is now `land` with no flag: it enqueues each PR, prints its queue position once and exits 0, and never sleeps or reads the queue again, so a waiting land no longer spends GraphQL quota; a later `land <pr>` still reads a removed entry (one comment, one enqueue, draft on the second red). The Mergify and local-queue waits are unchanged (#1287).

## 0.36.26 - 2026-12-02

- No changes in this package; bumped in lockstep.

## 0.36.25 - 2026-12-02

- `approvals.py check build` refuses an issue assigned to anyone but the account running the loop, not anyone but its spec's approver: since anyone can add `approved:spec`, an issue a teammate approved and its assignee builds now passes (#3282).

## 0.36.24 - 2026-12-02

- `acceptance.py` runs a `*.py` check as `uv run python <check>` from the repo root, executable or not, so it imports the project's packages; it prints a `SKIP` line with the reason for every file it does not run, so a check committed without its exec bit is seen, and never runs a dotfile, `.md`, `.txt` or `.json` file, whatever its mode (#3216).

## 0.36.23 - 2026-12-02

- No changes in this package; bumped in lockstep.

## 0.36.22 - 2026-12-02

- No changes in this package; bumped in lockstep.

## 0.36.21 - 2026-12-01

- `check merge` no longer refuses a high-risk PR for a verdict whose heading names a lower tier (`mid`, `small`), and a pin bump's verdicts are no longer judged by the tag's own tier rule: per-risk models in `agents.yml` replace the tier word (#2979).

## 0.36.20 - 2026-12-01

- No changes in this package; bumped in lockstep.

## 0.36.19 - 2026-12-01

- gatekeeper: `verifier_pass.py` is the one predicate of a Codex verifier pass on a head, read from a PR's REST reviews and comments by the rules of `passes()`: the verifier heading is the start of the body and the author is the PR's author, the account running the guard or a collaborator with write permission. A comment of `cloud_verifier.py`'s own (its `## Verifier report`, or a thread's `Head:` first) counts from such an author (#3003)
- `check merge` (and `land`) refuses an issue whose native parent carries an approver's stale `approved:spec`, with the parent's "an approver adds it again" line, whatever `spec.auto` says for the child (#3097).

## 0.36.18 - 2026-12-01

- `gatekeeper.py hold <n> [--why <reason>] [--release]`: sets (or lifts) the `loop:hold` label on an issue or PR with a comment naming who and why, the manager's stop or hold command; the pre-push and PR-create check in engineering-hooks refuse a held number's push and PR (#2998)

## 0.36.17 - 2026-12-01

- No changes in this package; bumped in lockstep.

## 0.36.16 - 2026-12-01

- `local-ci --record` (and `affected-tests --record`, `--rerun`, `--step`, `--head-proof`) on a checkout with changes is refused at once, naming the changed files, before it detaches, reads a step name's plan or a narrowed base, or takes the host's heavy slot, instead of running the whole gate and then recording nothing (#3006).

## 0.36.15 - 2026-12-01

- `check merge`'s second risk line names only the sources that gave a rating (the label, the verdict or both), and conflicting labels with no verdict no longer "disagree" with a verdict (#2962).

## 0.36.14 - 2026-12-01

- gatekeeper: `check merge` reports a verifier pass with no blocker or major whose only unrun items are `Not run: <step>, owner action: <what>` lines as `waits for the owner: <each action>` (exit 3), not `not satisfied`; `approvals.py verdict` posts a report's `Not run:` lines in the review's visible block so the gate can read them; the lead posts one owner card listing the actions (#994).

## 0.36.13 - 2026-12-01

- No changes in this package; bumped in lockstep.

## 0.36.12 - 2026-12-01

- No changes in this package; bumped in lockstep.

## 0.36.11 - 2026-12-01

- gatekeeper: tests pin one `inputs` reuse rule for `local-ci --record`, `gate-record <head>` and `land`'s read (`reusable`): a step reused for unchanged `paths` (two keyed steps), an input change ending the reuse in all three, and `approvals/local-ci` shared by every worktree of the clone through `git rev-parse --git-common-dir`, on purpose. The refusal reported by a consuming project came from a pack older than #2042, which made `gate-record` read a keyed step by its tree alone; no code change was needed (#3277).

## 0.36.10 - 2026-12-01

- gatekeeper: a required check whose name holds spaces, such as a called workflow's `loop / check`, is read as one check, so `loop:approvals merge` no longer waits on `loop` and `/` (#3246).

## 0.36.9 - 2026-12-01

- **Breaking for `loop.required: false`: a PR outside the loop exits 4 at `check merge` (#3218).** A person's PR with no loop trail now exits 4, not 1, so it can pass a required `loop:approvals` status; `land` still refuses it. A consumer repo's `ci:approvals` task (or whatever posts `loop:approvals` from `check merge`) must map exit 4 to `success` and keep 1 as `failure`, in the same PR that bumps its pins: left as it is, every person's PR reads 4 as a failure, as it read 1 before. Repos with the default `required: true` see no change.
- A loop trail is only what the loop leaves: a verifier review, or on the PR or an issue it links a claim (`Assigned:` or `Handover:` record), an `Approved: spec` or `Approved: plan` record, or a `loop:*` label. A bare `approved:spec` label no longer puts a PR into the loop, since a team may label every issue that way as its own approval; it is still the approval a loop PR needs.
- An outside PR that matches a risk rule (`risk.paths`, `risk:high`, or another risk term) exits 1 at `check merge`, naming the rule, until a person adds `approved:merge` after the head's last push: the same label rule as a feature branch's merge, so a later push voids it and a bot's label never counts.

## 0.36.8 - 2026-12-01

- **Breaking: no setting names who approves (#3181).** `loop.owner`, `loop.delegate`, `loop.delegate_spec` and `loop.approvers` are gone: an approval is the label itself (`approved:spec`, `approved:plan`, `approved:merge`), or the go and the record someone writes. Any labeler's approval counts once the keys are gone (labelling takes triage access), with the freshness rule unchanged (an `approved:spec` label counts when added after the spec's last edit) and the head-pinned go still the only go into the default branch. A bot or an app never approves: a label, status, go or record written by an account GitHub types as a bot, or whose login ends in `[bot]`, counts for nothing; the type is now fetched for label events, comment authors and commit statuses.
- **What a consumer repo changes, in the same PR that bumps its pins** (the old pinned scripts refuse the new names and the new ones refuse the old): delete `owner`, `delegate`, `delegate_spec` and `approvers` from its policy file (a policy that still sets one is refused, naming the key, and `check setup` prints that refusal); rename the `owner` value of `levels.<level>.spec` and `levels.<level>.merge` to `approval` (`owner` is refused, naming the rename); and drop `--by` from any script that calls `approve spec|plan|merge|breakglass` (the record is written the same, `By: owner` stays its wire format so records already on open issues stay valid, and a script still passing `--by` is refused, naming the fix). `approve ... --by delegate` and the `delegate <pr>` verb are removed.
- `approval` means an explicit approval by someone, never a bot; it keeps the record with its text digest beside the label for specs and plans. Break-glass is recorded by any non-bot account with write access, its status and record staying as the audit trail; there is no login to name.
- gatekeeper: `check build` no longer reads the lead's session labels or prints the `inherit.work_items` advice line (#3235).

## 0.36.7 - 2026-12-01

- gatekeeper: under Omnigent, `check build` prints one advice line when the lead's session doesn't name the issues the PR builds in its `inherit.work_items` label. It reads the labels with the host's Omnigent login, prints nothing without a login or a server (as in a cloud VM), and never fails the check (#3226).

## 0.36.6 - 2026-11-30

- No changes in this package; bumped in lockstep.

## 0.36.5 - 2026-11-30

- No changes in this package; bumped in lockstep.

## 0.36.4 - 2026-11-30

- No changes in this package; bumped in lockstep.

## 0.36.3 - 2026-11-30

- `check setup` warns, under its `on GitHub` group, when the repository's `allow_auto_merge` is off, and prints its findings under the same two group names as the new policy.md section "Where each setting lives", which lists every GitHub setting and every `docs/agents/gatekeeper.md` key the loop depends on and what happens when each is off (#3182).

## 0.36.2 - 2026-11-30

- gatekeeper: `loop.required` replaces `loop.opt_out`, inverted: `required: true` (the default) holds a PR with no loop trail, `required: false` lets it pass. A policy that still sets `opt_out` is refused at once, with no deprecation period, naming `required` (`check setup` prints the refusal). A consumer repo whose `docs/agents/gatekeeper.md` sets `loop.opt_out: true` must write `loop.required: false` before it bumps its pins; one that never set `opt_out` changes nothing (#3183).

## 0.36.1 - 2026-11-30

- No changes in this package; bumped in lockstep.

## 0.36.0 - 2026-11-30

- gatekeeper: `land.needs` (capability tags such as `env:loop-work`, `net:forge-direct`) replaces `land.where`, which is gone and refused with a pointer to it: `land` refuses, naming the missing tags, the host config key and the matching environments, where the host or cloud route's offers (`offers`, `offers.<owner>/<repo>`, `host.<name>.offers*`, `cloud.<kind>.offers` in `${XDG_CONFIG_HOME:-~/.config}/engineering-loop/host`, defaults `os:<platform>` plus `net:forge-direct` on a host and `os:linux` plus `env:loop-work` in a cloud session) lack one; a malformed tag or unreadable host config is refused; new read-only `match-hosts [--repo] [--needs] [--json]` verb lists the matching environments (#3133).

## 0.1.43 - 2026-11-30

- gatekeeper: `verifier.same_family` adds `when_unavailable`, landing a same-family verdict at any risk level only when the verdict's `Routes:` record (read from `<report>.routes` and posted by `record verdict`) shows every other-family route from `${XDG_CONFIG_HOME:-~/.config}/engineering-loop/host` (`verifier_routes`) off or unavailable at verifier start, refusing otherwise and naming the route that was available; removes the dated same-family policy override (#3132).

## 0.1.42 - 2026-11-29

- `heavy <command>` now runs inside `heavy_slot()`, exports `LOOP_GATE_SLOT_HELD` so nested `heavy` calls reuse the slot, and holds the slot until the command's process group and tracked detached descendants exit via `scripts/job.py` (moved to `gatekeeper` so `gatekeeper` needs no upward dependency on `loop`); `take_slot()` adds host-config load-ceiling (`max_load_1m`, `load_wait_seconds`) and concurrent-job memory/swap admission (`min_available_mb`, `max_swap_used_mb`) that free the slot and exit with `loop.machine_exit` on timeout; and `orchestration_host = true` makes `heavy` and `heavy --check` refuse with `machine_exit` before starting unless `--override <reason>` is supplied and logged (#3128).

## 0.1.41 - 2026-11-29

- `record verdict` skips posting a duplicate PR review and inline threads when an identical verdict (same head, review body and inline findings) is already on the PR (#3101).

## 0.1.40 - 2026-11-29

- `check merge` accepts a not-satisfied verdict on an unchanged head when a spec approval newer than it closes every finding in it by name (`Closes: F1 of the pass-<n> verdict on <sha>`, written by the new `approve spec --closes`), printing each finding with its approval and running no new pass; a finding left open, an earlier approval or one naming nothing still blocks (#2992).

## 0.1.39 - 2026-11-29

- `land` from a cloud session whose proxy refuses the REST merge with a path rule ("not permitted through this proxy") now names both fixes: attach the repo with push access (`add_repo`), or land from a host checkout (#1789).

## 0.1.38 - 2026-11-28

- gatekeeper: `write-pending`, run on the host that lands, writes the `gate` status of each open PR head whose pass record is on origin and pushes a cloud verifier's event branch to its `refs/loop/` ref, since a cloud session's proxy refuses both writes; it runs no gate and writes nothing no record backs. The refusal lines of `local-ci --record` and the events push name it (#3053).

## 0.1.37 - 2026-11-28

- `approvals.py report` and `verdict` refuse a blocker or major with a `Sibling: … not run` line unless the report's `Budget:` line says why (#3033).

## 0.1.36 - 2026-11-28

- `approvals.py verdict` (and `report --prior <previous report>`) refuses a delta pass's major whose `Mutant:` isn't on the previous pass's `Mutants:` lines (#3032).

## 0.1.35 - 2026-11-28

- The verifier-report `Path:` check reads a `Path:` line at the start of a line, in any case, outside a code fence, and the `present at` refusal reads the parsed `Origin:` value, so any spacing after `Origin:` is refused (#3051).

## 0.1.34 - 2026-11-28

- `loop.required_checks` in the policy lists check names that must be green on the head even when the forge requires none: `check merge` and `land` hold the merge on a listed check that is missing or not green, and name it. Where the forge does require checks, the list adds to them; a policy without the key behaves as before (#3023)

## 0.1.33 - 2026-11-28

- `approvals.py report` and `verdict` refuse a blocker or major with no `Breaks:` line (and no `Path:` line for a standing bar), refuse a delta finding with no `Origin:` line or a `present at` major that breaks no Acceptance line, and read `SATISFIED:` from the counts (#3031).

## 0.1.32 - 2026-11-28

- The `reviewed()`, `carries()` and `rerun_tests()` docstrings and `engineering-loop`'s R5 say what the code does: a clean merge of the base or a clean rebase carries a verdict with no setting, and only a failed test the change did not select again is a flake candidate (#2966).

## 0.1.31 - 2026-11-28

- `check merge` and `land` read loop.md's new `verifier.same_family` (`never`, the default, `low` or `high`): the highest risk level at which a verdict from the author's own family may land (a heading naming `same-family`, the family of the PR body's `Impl:` signature, or none), refusing above it and naming the setting; `verifier.same_family_until` (a quoted `YYYY-MM-DD`, checked when the policy loads) lifts it to `high` through that day for an outage and falls back after (#609).

## 0.1.30 - 2026-11-28

- `carry_over_main`, `loop.ci` and `loop.batch_queue` are gone: a policy that sets one is refused, naming the key. A merge of the base into a PR head keeps the verdict only when git shows it added nothing (same tree, or a clean merge with an empty `--remerge-diff`). `check queue` and `batch` were already gone; the narrowed `local-ci` of a repo with no CI and its rerun warning go with `ci`. (#654)

## 0.1.29 - 2026-11-28

- `gatekeeper.py --help`, `SKILL.md` and `verbs.md` say what the code does, in six places: check setup's Mergify drift check is named among the reads of the checkout's policy (and the differing-copy warning only where the base's copy is read); the verifier-review paragraph states its two exceptions; the `check`, `rerun-tests`, `gate-record` and `record approval` listings and usages say when the whole selection reruns, how a step is found by its inputs, what a head with no tree prints, and that a breakglass withdrawal still takes `--head`. Tests pin the wording (#2952).

## 0.1.28 - 2026-11-28

- `check merge`, `land` and `record verdict` print the risk a PR's `risk:*` label and the verifier's `Risk:` line state (`risk: medium`) instead of `risk: low` when no gate rule rates it higher, and name both when they disagree; `land` no longer reports "the PR closes no open issue" for a merged PR whose `Closes #n` issue the merge closed (#2876).

## 0.1.27 - 2026-11-28

- `gatekeeper.py`'s module docstring, and so `gatekeeper.py --help`, is a short summary (72 KB before); each verb has its own `--help`, and the full usage lines and prose it held are in the new `verbs.md` (#2834).

## 0.1.26 - 2026-11-28

- A generated bump of any pack of this repository counts as a mechanical pack bump: its `apm.yml` may change the `ref:` lines of several `kzarzycki/agent-skills/<pack>` dependencies at once, each to a stable or `-next` tag of its own pack (`omnigent-v0.1.34-next`), and its spec needs no approval (#2926).

## 0.1.25 - 2026-11-28

- `check merge` accepts a pass at the cap or later with only minors open once the PR body carries the lead's `Cap: #<follow-up>` line, as it does for majors; a blocker, a pass below the cap, a verdict with nothing open, or a verdict whose posted summary carries a `Not run:` line (a run never made) still refuses. `verdict` now keeps that `Not run:` line in the posted summary (#2925).

## 0.1.24 - 2026-11-28

- `approvals.py land --json` prints, after its usual output, one JSON line per PR it judged: `pr`, `head`, `state` (`merged`, `queued`, `waiting`, `needs-owner`, `refused`), `cause` and `url`, so a caller that routes on the exit code can tell a queued PR from a merged one, a red base from a PR's fault, and a running check from a wait on a person. Exit codes and the output without `--json` are unchanged (#2829).

## 0.1.23 - 2026-11-27

- `land` under `land.queue: mergify` tries a hand-over call GitHub answers with a 5xx again (after 2, 10 and 30 seconds); one that still fails ends `land` (and `land --wait`) with exit 1 and one line naming the error, so exit 0 means queued or merged (#2405).

## 0.1.22 - 2026-11-27

- `approvals.py check session <pr>` fails a PR body whose `Impl:` line has no `Session: <server>/c/<id>` part, and `check merge` runs the same check; a body with no `Impl:` line passes. A lead's `Impl:` signature carries its session link, and `lead.md` step 1 runs `claim <issue>` when it takes the issue (#2825).

## 0.1.21 - 2026-11-27

- Gate records and loop events move off `refs/heads/`: a host publishes a record at `refs/loop/gate/<tree>-<key>` and an event at `refs/loop/<kind>/<branch>`, and a cloud session whose push is refused still pushes the `loop-gate/` or `loop-event/` branch, which the new `loop-refs.yml` workflow moves and deletes. Every reader reads `refs/loop/` first, then the branch, and `drop_records` sweeps both names. The first `land` after the upgrade (and `prune-records`) runs one sweep that moves the old branches and deletes `claude/*` branches whose PR is merged or closed (#2821).

## 0.1.20 - 2026-11-26

- The `land` docstring now says the GitHub merge queue path still sweeps `loop-gate/` record branches (#2785).

## 0.1.19 - 2026-11-26

- The first claim from a cloud session now sets the issue `Session` field where no issue holds a value yet: `check setup` reads the field's id over GraphQL (else REST) and records it as `loop.session_field_id` in `docs/agents/gatekeeper.md` (commit it), and a claim where GraphQL is refused reads it first. A repo with no recorded id behaves as before (#2690).

## 0.1.18 - 2026-11-26

- gatekeeper: the forge's remote is the current branch's upstream's remote, else `forge_remote` in the policy's `loop` section, else `origin`, one helper (`events.forge_remote`) every fetch, push and policy read of `approvals.py` and the loop events goes through, so a worktree whose branch tracks a fork judges and lands against the fork's repo and base (#2710).

## 0.1.17 - 2026-11-26

gatekeeper: a cloud session's loop event is also pushed as the branch `loop-event/<kind>/<branch>`, which its proxy lets a VM write, so a supervisor reading `events.py read` sees a cloud lead's `wait-on`, `end-on done` and `end-on needs-owner`; `read`, `wait` and `clear` take the branch form (either `loop-event/` or `claude/loop-event/`) beside `refs/loop/`, so `land` and `reap` remove it with the PR's other refs (#1603).
- `loop-gate/<tree>-<key>` record branches no longer pile up on origin (#1869). Only `land`'s own merge deleted them, so a PR merged through Mergify or a merge queue, merged by hand, or closed unmerged left its records behind, and a cloud session cannot delete a ref. Now every `land` ends with the same sweep (new `approvals.py prune-records [--head <sha>...]` runs it by hand): it deletes the records of each named PR that is merged by then, and any record over a day old whose tree is no open PR's head. A refused delete or unreadable PR list is one warning line and never fails the land. A consuming repo gets this with the release, with no workflow to add.
- gatekeeper: a queue red on a diff no test can reach is retried, never counted against the head (#2146). When the PR's changed files hold no `select.build_inputs` file and touch no `select.checks` path (the cut `affected-tests` runs by), a `failed_checks` removal from GitHub's merge queue, or a dequeue by Mergify, leaves the PR ready and enqueues it again, so a flaky test or a loaded runner no longer turns an unrelated PR back to draft on its second red. After 3 such reds at one head the next counts as any other, so a suite broken everywhere still stops the PR; a diff that reaches a test, and a project with no `select`, count every red as before. The GitHub queue also retries a red whose every failed test (the `FAILED <id>` lines of the failing job's log) has an open `Flaky: <test id>` issue, counting it against the same 3 retries; a log with no such line, or one test without an issue, counts as before (Mergify's dequeue reads the failed jobs its status comment links for the last attempt, and retries on the same two grounds, only from a comment whose `left_at` is after the head's push, the last ready and the last retry record at the head; every red required check must be a known flake). A pre-push hook calls `affected-tests` for the same cut: a CI-only diff selects no product test.
gatekeeper: `land` writes the landed head's record into its `land` status before it deletes the record ref (`Landed: record <tree>-<key>`, or `Landed: no record`), and `loop-metrics` reads that status per merged PR and prints `merged with no record N of M` again, in place of `not measured yet (#2310)` (#2310).
- tests: the queue's select test (`test_the_floor_finds_a_select_prs_record_from_a_batch_checkout`) sets `GATE_SLOTS=off` and a cache of its own, so a bare run takes none of the host's real gate slots and no longer fails after 60 s on a host whose slots are all held (#2339).
gatekeeper: a `select.checks` command that `affected-tests` runs for a non-product change is stopped at `timeouts.run` with its process group, all the checks together, exiting 124 with one line naming the budget; it ran unbounded and held the host's heavy slot (#2346).
gatekeeper: a timed-out `affected-tests` run with no `Affected tests:` line names the missing line ("the whole suite (no `Affected tests:` line)"), not `Gate: full`, which the project may never have set (#2361). engineering-loop: worker.md says what `affected-tests --record` records nothing for (a run that fails, one with no `Affected tests:` line, the opt-out's full check, a gate with `gate_steps`), and SKILL.md says a selection over half the suite runs as picked, with a skill-text test against drifting back.
- `check merge` under `GITHUB_ACTIONS` refuses a checked-out commit only when it is not on the base's history (`git merge-base --is-ancestor`), not when it is no longer the base's tip: a base that moved during the job leaves an older base commit, which the drift check then judges by its script and rule files (#2464).
- `levels.<level>.rerun` now defaults to `false` at every level; `high` and `critical` used to default to `true`. A repo that has a workflow pushing the rerun record opts in with `levels: {high: {rerun: true}, critical: {rerun: true}}` in `docs/agents/gatekeeper.md`; until then a high-rated head merges on the worker's record (#2472).
- `check merge`, `land` and `check setup` name a missing rerun workflow: where `levels.<level>.rerun` is on, the repo has CI and no workflow runs `local-ci --record --rerun` (directly or through a mise task), the refusal says the rerun record can't come and gives both fixes, instead of reading as a wait; `check setup` prints the same line for each such level and exits as before (#2473).
- A setting or section the gatekeeper doesn't know, under `levels` too, now prints one line (`<file> sets <key>, which this gatekeeper (<version>) doesn't know: this repo's policy needs a newer pack; merge main`) and the run goes on as if the key were absent, instead of refusing every command: a repo's main may set a key only a newer pack knows. A key within a small edit distance of a known key in the same section (`rerunn`) is still refused, naming the key it probably meant, and so is a wrong type on a known key (#2475).
- gatekeeper: finds the `omnigent-agents` script in the installed copy of the pack, never a developer checkout: a checkout (a git tree holding the marketplace file) is searched only where `AGENT_SKILLS_CHECKOUT` is set, as the pack's own tests set it (#2485).
- `check build` writes an `Owner: <session link>` record on the PR whenever the run has a session to name, and exits 1 when it cannot write it; a run with no session writes none and is not refused (#2494).
- `session_link` reads the lead's own link from `OMNIGENT_SESSION_LINK` (a `<server>/c/<id>` link, with no query, fragment or credentials) when the server variables are absent, so a cloud lead's `Owner:` record and claim carry its link (#2495).
- `claim <issue>` leaves an early claim as an `Assigned: @` record on the issue with the lead's session link, `--takeover` a `Handover:` record and `--release` a `Released:` one; `check build` exits 1 naming the holder when another session holds an unreleased claim, whenever the run has a session to name; a run with no session writes and reads no claim and is not refused (#2498).
- `record waiting <pr> --on <what> [--within <span>]` writes a `Waiting on:` record with a `Deadline:` (default 24h) on a PR that waits on another agent tree's go, and `--clear` ends it; the gate reads nothing of it, so a project that never writes one changes nothing (#2501).
gatekeeper: `select.non_product` lists globs of config that no build or test reads; such a path is non-product as `docs/*` is, so a docs and config diff selects no suite (`0 selected: non-product`) and only the checks its files can fail. A `build_inputs` glob or a check's `paths` still wins, and a project without the setting keeps the old rule that an unclear path tests (#2511).
- gatekeeper: `land` hands a PR whose test selection is the whole suite (loop.md's `Gate: full`, no `Affected tests:` selector, or a build input under `select.build_inputs_in_queue: full`) to the merge queue with a `loop:solo` label, which the rendered `.mergify.yml`'s `solo` queue rule (`batch_size: 1`) takes, so it is tested and merged in a batch of its own and affected-tests PRs batch as before; `timeouts --check` fails when the file drifts from it (#2553).
- gatekeeper: the pack's own CI finds its scripts in the checkout it runs in: a checkout counts when it is the `GITHUB_WORKSPACE` of the job running there, so main's push run, the nightly and the tag check run `nightly.py moved` again (#2560).
- gatekeeper: `check merge` and `land` print one line per required check that failed on the base's tip (its latest push run), with the run's link, and go on: a warning, since a flaky test must not block every landing. A run that failed before any test ran (no failed-test artifact) is refused instead, and a forge read that fails is said, not silent (#2565).
gatekeeper: the deny list (`LOOP_DENY_LIST`) lets an Omnigent session link (`<scheme>://<host>[:port]/c/<32 hex id>`) through, so a listed host name inside one no longer refuses a post, and still refuses the same name anywhere else; `gatekeeper.py`, engineering-loop's `nightly.py` and `omnigent_agent.py` now share the one check in `scripts/denylist.py`, and engineering-loop's public-repo rule says session links may be posted (#2571).
gatekeeper: two tests pin that a cloud session's green `local-ci --record` records and pushes the head's pass, and a failing gate records and pushes nothing (#2579).
- `session_link` takes the lead's own `OMNIGENT_SESSION_LINK` before the runner's primary session, which names the root of the session tree and so a manager, not the lead, when the lead was started under one (#2583).
- engineering-loop: `affected-tests` runs no test for a change that selects the whole suite (a declared `select.whole_suite` file; `select.checks` still run) when the project's CI is the merge proof (`loop.ci` not false): it records `whole suite selected; CI runs it` as the head's tests pass, and `--local` runs the suite here (#2621).
gatekeeper: `installed_scripts()` also finds a skill installed at user level (`~/.agents/skills/<skill>`, `~/.claude/skills/<skill>`), after the existing layouts, so a gatekeeper run from a checkout's source tree reaps worker sessions and starts `own-pr` instead of reporting `omnigent_agent.py is not installed` (#2664).
- a cloud claim that cannot find the `Session` field's id says the supervisor sets the field from the claim's record, not that a person should set it by hand (#2677).
- gatekeeper: the queue-only variant of `mergify.yml` names an always-on `lint` job beside the gated gate, and ships `queue-only-ci.yml`, the CI it describes, so a lint failure no longer first shows in the merge queue (#2687). policy.md tells a project whose `docs/agents/gatekeeper.md` says a PR head runs nothing to rewrite it to the lint rule.

## 0.1.16 - 2026-11-25

- A `gate_steps` step may set `on_demand: true`: `local-ci` and `local-ci --record` skip it, saying so in one line, `land` never needs it, and a `gate_steps` with every step on demand is refused; `local-ci --record --step <name>` runs only the named steps and records, publishes and reuses each pass by its inputs key, writing no `gate` status (#2295).
- gatekeeper: a claim names the Omnigent session that holds the issue (#2324). Under Omnigent, `check build`'s `Assigned:` record adds `Session: <server>/c/<lead's session id>` (the lead's, also when a worker or verifier runs it) and the issue's `Session` issue field is set to the same link with `setIssueFieldValue`. The field is optional and the account's owner creates it: without it, or where GitHub refuses GraphQL, the run makes one lookup and prints one line, and the claim, the record and the exit code are as before; a refused write is one line. Outside Omnigent nothing changes. Where GitHub refuses GraphQL, the field is set over REST (`POST .../issues/<n>/issue-field-values`), with its id read off an issue already carrying a value. `check setup` reports a missing `Session` field in one line with the steps to create it on GitHub, and exits as before.
- queue-select prints the floor for a project with no `Affected tests:` line (the `select` cut, then the full check), so a batch never merges a PR with no record untested; the refusal for an empty selection stays as a guard (#2362).
- `check build` and `check merge` no longer record a delegate's `approved:spec` label (added under the owner's login) as the owner's approval; an issue with the delegate's current record is left alone (#2430).
- gatekeeper: `timeouts.run` stays the one gate budget, and a selection over it fails fast (#2445). `timeouts --check` now also names, one line each, a marked workflow job's `timeout-minutes` (`# timeouts.run` after it), the variable loop.md's `Wall-clock variable:` names, a hand-set `land.wait`, and a nightly workflow (`# timeouts: nightly`) whose push paths differ from `select.build_inputs`. `durations --record` turns the nightly's JUnit XML or `--durations=0` output into the durations file `shards --durations` reads. `affected-tests` estimates a whole-suite run (recorded seconds over `GATE_WORKERS`, plus `GATE_SETUP_SECONDS`; per shard under `select.shards`) and exits 124 in one line when it is over 80% of `timeouts.run`; with no recorded durations it says so and runs. Each run records its estimate beside its actual time, and `durations --report` flags drift over 25%. New `select.build_inputs_in_queue: floor | full` (default `floor`): in the merge queue a build input selects the other changed files' tests plus, for `uv.lock`, the tests that import a package whose version moved, and the run after merge covers the rest.

## 0.1.15 - 2026-11-24

- `rerun-tests` reads the JUnit XML report that loop.md's new `Test report: <path>` line names. If the report shows zero tests where the red run had some, the rerun prints `rerun did not run: zero tests collected` and exits 75, rather than reading as a flake that passed. Before the rerun starts, it removes any report an earlier run left. A red rerun that wrote no report failed before its tests ran, so it stays red again (#2277).

## 0.1.14 - 2026-11-24

- gatekeeper: breakglass.md names the re-run of the proof by what it runs, `approvals.py rerun-tests` on the failed ids (the red run's whole selection, R5), never the failed ids alone; this repo's `qualify` calls it on a rerun attempt of a red batch run and on a `tests` dispatch (#1794).
- `approvals.py land` starts the omnigent-agents skill's `omnigent_agent.py own-pr <owner/name#N>` detached for each PR it names, so a merge-queue dequeue of a PR a lead lands, or took over, reaches that lead (#2161).
- gatekeeper: `affected-tests` runs the narrowest set it can name where it can't tell exactly, instead of nothing: a `--base` git can't resolve (the all-zeros SHA of a new branch) selects against the merge base with the branch's base, and a loop.md with no `Affected tests:` line runs gatekeeper.md's `select` cut, then `mise run check` for a change the cut can't settle. Zero runs only for a change of non-product paths, saying `0 selected: non-product`. This repo's batch selector (`tools/affected_tests.py`) follows the same rule: a build input (`pyproject.toml`, `uv.lock`, `mise.toml`, the root `conftest.py`) runs the whole suite, a nested `conftest.py` the tests under its directory, a file a test reads by path that test, and a file no test names its package's or directory's tests; a selection of over half the test files still runs as picked (#2217).
- gatekeeper: `select.shards: <n>` in gatekeeper.md splits a whole-suite selection into `n` disjoint shards balanced by the last full run's durations (`approvals.py shards`, never more shards than items); a CI job records a shard's pass with `shards --record <head> --shard <i> --command <cmd>`, R1's record keyed by the tree and the shard's command, and the run passes when `shards --passed` finds every shard's. Off by default; a narrow selection is never split (#2229).
- gatekeeper: `scripts/loop_metrics.py` (`loop-metrics <owner/repo>... --since <date>`) prints one read-only line per repo for the week: merged PRs, median ready->merged time, runner-minutes per merged PR (a queue batch's minutes split evenly), reverts and red nights, and the week before beside them. `merged with no record` prints `not measured yet (#2310)`: a record ref is deleted at landing (#2233).
- gatekeeper: each `levels` entry takes `rerun` (default `false` for `low`, `true` for `high` and `critical`). With it on, `check merge` and `land` refuse a head whose only proof is the worker's record: they wait for an independent rerun of its selection on its tree, a `local-ci --record --rerun` record that an app pushed (a CI run) or that a verifier pass on the head names on a `Rerun: <commit>` line. `local-ci --record --rerun` reruns the selection reusing no pass and keys its record apart from the worker's. `check rerun <pr>` says whether a head needs a rerun, and `--no-push` keeps the rerun's record as a local branch for a CI job without a write token; this repo's `rerun.yml` runs the selection with a read-only token and pushes the record from a second job that runs none of the PR's code `verdict` carries the report's `Rerun:` line into the review, and `report` warns on a high-risk report naming none where there is no CI; a head of the same tree keeps the rerun its carried verdict named; `check rerun` says `not needed` wherever `check merge` asks no verifier pass; only the account `loop.rerun_pusher` names (default `github-actions[bot]`) counts as the CI's push `check rerun` writes nothing: it reads the owner's approval labels as `check merge` would record them, without recording them (policy.md, Independent rerun) (#2240).
- gatekeeper: a second queue timeout at the same head stops requeueing (#2308). The PR stays out of the queue with one line naming `timeouts.run` and its length, and `land` exits 3 as a wait on a person: raise the budget or shard the suite. The first timeout still requeues. GitHub's queue counts the head's timeout removals from its own timeline (`checks_timed_out`, or `failed_checks` whose required checks only timed out); Mergify's from the `Timed out in the merge queue` record land comments at the first, then a `Timed out twice in the merge queue` record, which a new head, a ready-again or a changed `timeouts.run` lifts; the GitHub queue leaves the same record at its stop, so its stop lifts the same ways. A Mergify stop that lifts asks Mergify to queue the head again (`@mergifyio queue`, as after an eviction), and a second timeout counts only when the timed-out queue check finished after the first record.
- `check build` and `check merge` say why a row line or `spec:paths` left a spec to the owner only while the owner's approval is missing; with the approval recorded, those lines no longer refuse the PR (#2392).

## 0.1.13 - 2026-11-24

- gatekeeper: gatekeeper.md's `select` (`build_inputs`, optional `checks`) cuts `affected-tests` and the narrowed gate (`local-ci --record`, with or without `--base`, and `local-ci <pr>` under `ci: false`) by build input: a change whose every file is non-product (docs, prose, `.agents/`, `.claude/`, the pack's `apm.yml` and lock, or a check's paths) skips the `Affected tests:` command and runs only the checks it touches, so a docs, skills or pack-bump PR skips the build and the suites; a moved file counts under both its names, and a path matching neither list and the policy files count as build inputs, and a project whose tests read a file under `docs/`, `.claude/`, `.agents/` or any `.md` lists it in `build_inputs`; the change is the head's commits since the base (`local-ci <pr>`, `land` and the merge queue read the PR's head from any checkout), and uncommitted or untracked changes, a diff git can't list, or `select` without `build_inputs` cut nothing; a narrowed record of a non-product change is keyed by the checks it ran, and `gate-record`, `land` and the merge queue find it (#1638).
- gatekeeper: one `timeouts` block in gatekeeper.md (`test: 60s`, `run: 60m` by default, today's values) sets every time limit of a run, so raising one moves the others: the Mergify queue's `checks_timeout` (`approvals.py queue-config`, and `gatekeeper.py timeouts --mergify`, render it into `.mergify.yml`, `timeouts --check` and `check setup` say when the file is out of step), a CI job's `timeout-minutes` (printed by `gatekeeper.py timeouts` for the templates that render workflows) and `land --wait`'s ceiling, the queue's checks timeout plus one more run (2 hours with nothing set, 8 hours with `run: 4h`). `land.wait` is deprecated: a set value still overrides the ceiling, with a `deprecated:` line. The landing lock's staleness stays 2 hours. A malformed duration is refused, naming the key. `affected-tests` stops a run still going at `timeouts.run` and exits 124 with one line naming the budget, the selection's size where it knows it (the whole suite under `Gate: full`; else unknown, with the count of changed files) and that it ran unsharded. A timeout is never a test's failure: a GitHub merge queue removal whose required checks only timed out counts for nothing, and a Mergify dequeue its check run calls a timeout is queued again instead of evicted (#2228).

## 0.1.12 - 2026-11-24

- gatekeeper: `approvals.py rerun-tests` runs the red head's own `docs/agents/loop.md` `Affected tests:` line, never the base's, so a head behind its base no longer runs a `mise` task its tree lacks. A rerun that ran no test (the command can't start, the red head has no `Affected tests:` line, or a red exit whose `mise run <task>` mise doesn't define) prints `rerun did not run: <why>` and exits 75, never "red again: the change caused it" (#2275).
- gatekeeper: `approvals.py queue-select [<base>]` ships R6's batch selection for a consumer's merge-queue job. Run on the batch checked out at HEAD, it splits the batch into PRs (Mergify's `Merge of PR <n>` and GitHub's `Merge pull request #<n>` commits), reads each PR's record of its `Affected tests:` run, and prints one command per line for the job to run, each to pass: the `select.unkeyed` checks, then `affected-tests --base <branch point>` for each PR with no record, so a PR with a record runs nothing. Where the commits don't split into PRs it prints the batch's `affected-tests --base <base>`. It exits 1 with `queue-select: refused: <why>` when that is nothing to run while a PR has no record. A project whose selection is a command rather than a per-test map needs nothing else; this repo's `test-batch` narrows the same split and records with its pytest map (#2279).

## 0.1.11 - 2026-11-24

- gatekeeper: a migration row's spec is credited to its approved parent story, whatever `spec.auto` says. A closing issue nothing else covers needs no approval of its own when it is a GitHub sub-issue whose body opens with `Part of #<parent> (row <name>)` naming that parent, the parent's spec carries `approved:spec` and a current record (checked as a direct link's, so a stale parent approval covers nothing), its author can write to the repo, and neither `risk:high` on the issue or the PR, the risk rule nor `risk.critical_paths` holds. `check` prints `#141: covered by #140's approved spec (row "pack pin")` for a credited row and names the missing piece for one it doesn't. The `sub-issue` kind and the row rule share one parent check (`parent_gaps`), and no forge call is added (#2266).

## 0.1.10 - 2026-11-24

- gatekeeper: `land.batch_size` sets the Mergify queue's PRs per batch (1: one PR per entry), and `approvals.py queue-config` renders `.mergify.yml` from the pack's mergify.yml with it and `batch_wait_seconds`. The template merges a batch only on `check-success = queue-run`, a CI job that passes once the batch's test step ran its selection, so a path that skips that step merges nothing (#2178). On the local queue, `land` refuses a head with no record of loop.md's `Affected tests:` run against its merge base (the record `affected-tests --record` writes and the batch floor reads, one key builder for both), naming that record and `affected-tests --record`; without an `Affected tests:` line, or under `Gate: full` or `gate_steps`, it reads the gate's record and names `local-ci --record`. A break-glass PR is not held (#2178). `affected-tests --record` records a passing narrowed run as `local-ci --record` records one, pushed as its `loop-gate/` branch, and `gate-record <head> -- <narrowed command>` reads it; a failing run, or one that can't tell, records nothing (#2178).

## 0.1.9 - 2026-11-24

- gatekeeper: `land <pr> --wait` on a PR in GitHub's merge queue, or queued for Mergify, waits until the queue merges it (exit 0) or takes it out, instead of exiting 0 once it is queued, which left a lead re-running `land` until the merge, each run re-reading the login, the permission, the rules and the merged high-risk PRs. Between rounds it reads only the PR's state, head, queue entry and labels, one GraphQL call a minute (two ETag reads on REST). A refused `gh api user` is kept for the process, and a REST read GitHub refused or rate-limited is not asked again within its round (#2101).
- `mergify.yml` sets `merge_conditions: [-conflict]` on the queue rule, so Mergify never checks a PR in place on its own branch (where the test step does not run): every merge goes through a draft PR (#2157). The header names the doc that says so; its comment on `max_checks_retries` no longer claims that setting keeps batches off the PR. A config test fails if in-place checks are allowed again. `tools/affected_tests.py` selects a package's whole test dir for a changed file under its `scripts/` or `src/` that no test names or ran.
- gatekeeper: a PR carrying `loop:hold` is refused at merge, by `land` and `check merge` alike, with `#<n> is held (loop:hold): see the hold comment on the PR`, so a bare `land` skips it and `land <n> --only` exits 1 without writing to it; `.mergify.yml` and its template take no PR carrying it, which lets a lead or another coordinator hold a PR it must not land (#2162).
- gatekeeper: a closing link to another repo's issue is no longer judged as the PR's own issue. `closing_issues()` keeps only GitHub's closing references into the PR's repo, as `closed()` does (the comparison is now `in_repo()`), so a PR body that closes a sibling repo's issue no longer fails `check merge` on that issue's missing spec record, nor passes on its approved one (#2165).
- gatekeeper: `land --wait` waits as long as the project's `land.wait` (a duration such as `2h` or `4h30m`; default 2 hours as before), so a project whose queue's checks run longer than 2 hours no longer has its land stopped while the PR is still being checked; the stop message names the configured time. A stop on a PR a merge queue holds, or whose checks run, leaves its `land` event `waiting` and writes no `needs-owner`; `needs-owner` stays for one nothing is moving. The landing lock's staleness stays 2 hours whatever `land.wait` is. `breakglass.max_age` shares the duration parser, so it also takes minutes and `1d12h` forms (#2172).
- gatekeeper: `approvals.py rerun-tests <failed-tests.json> --red <head> [--base <rev>]` is a red run's one rerun (R5): from the red run's failed test ids, its head and its base it recomputes the selection and runs loop.md's `Affected tests:` line against `<head>` when the change since the red reselects every failed test (the failed tests plus what the fix reaches), else against the base (the red run's whole selection, in its order); a failed test that passes there is named a flake, red again stays red, and one line says which case and why. Never the failed tests alone, and nothing is stored (#2177).
- gatekeeper: `select.unkeyed` in gatekeeper.md lists the checks whose pass is never reused, such as a step that reads a live service or the host itself. `local-ci`, `local-ci --record` and `reusable` always run such a step, and `no_pass` says why (#2180).
- gatekeeper: when the board refuses a `Low` risk, the line says the verifier's `Risk:` line alone shows the risk, instead of naming a `risk:high` label the PR doesn't carry (#2194).

## 0.1.8 - 2026-11-23

- gatekeeper: `check merge` runs loop.md's `pre_land` as `land` does (one shared run, `pre_land_run`), in a temporary worktree of the base's tip once nothing else holds the merge, so it never calls clear a PR `land` would refuse with "Refused by the pre-land check": a refusal prints `` `<cmd>` refuses it against <base> at <tip>, exiting <code>: land leaves it out `` with its output's end and exits 3 (a wait, since land keeps the PR ready), posting no comment. While something else holds the merge, or from a clone with no working tree, it prints `pre_land not run: <cmd>` instead (#2074).
- gatekeeper: `land.queue: github` is a valid policy value beside `mergify`. Where the base's ruleset requires a merge queue `land` hands PRs to GitHub's queue as before; where it requires none, `land` and `check stalled` refuse the setting and name the missing `merge_queue` rule, since `land` would otherwise merge each PR itself. `check stalled` now picks the queue in `land`'s order, so a base whose ruleset requires GitHub's queue is judged by it even under `queue: mergify` (#2091).
- gatekeeper: the GitHub adapter reads a PR's REST file list (`pulls/N/files`) once per run, forgetting it only after a write to GitHub or a wait's fresh read, so one brief on the REST path makes one call, not 30 to 60 (#2092).
- gatekeeper: `closes_nothing` no longer refuses a PR a `bot` section covers, such as a release workflow's own `cz bump` PR, whose `Part of` names a standing release epic that stays open across releases; an ordinary `Part of` PR, or the same PR with a person's commit on it, is still refused (#2103).

## 0.1.7 - 2026-11-23

- gatekeeper: `affected-tests` runs nothing when it can't tell what a change affects, says so in one line and exits 0, never the whole suite, which the nightly runs: a loop.md with no `Affected tests:` line, and a `--base` git can't resolve (the push of a new branch), no longer fall back to `mise run check`. Only the opt-out `Gate: full`, the project's own choice, still runs `check` (#1872).
- gatekeeper: a bump the gate proves mechanical (a pack bump whose `apm.yml` moves only the pack's `ref:` line, or a pin to a released pack tag) is no longer refused for naming no issue; any other PR, a `bot` section's other PRs and the release fold included, still needs its `Closes #<n>` (#2040).
- gatekeeper: a pack bump a cloud agent pushes to a `bot` section's `branch` gets the verifier-review exemption when its files are a released tag's byte for byte (`pin_target`), whoever its commits name, and a rename the tag makes no longer refuses it. The agent's `Claude <noreply@anthropic.com>` identity is the GitHub user `claude`'s, not no account, so its commits read as another account's push and the exemption never applied. A bump the tag doesn't prove keeps the commit-author check (#2059).

## 0.1.6 - 2026-11-23

- gatekeeper: a run answers a repeat of the same plain `gh api` read within 20 s from memory, emptied by any write, so one `approve merge` or `record verdict` no longer reads its PR three or four times (#2016).
- gatekeeper: under `land.queue: mergify`, a `land` success on a head counts as land's hand-over only when it is newer than land's last `Evicted from the merge queue` comment naming that head. A cloud eviction, whose `land: error` status is refused, left the old success newest, and Mergify labels `loop:dequeued` after every draft of a PR it held, so each re-land evicted the PR again and never handed it over. Now that label comes off as stale and the head is handed over again, in `land` and in `check stalled` (#2029).
- gatekeeper: a Mergify hand-over at a head `land` evicted before also comments `@mergifyio queue`, once per hand-over. Mergify does not take back a PR it dequeued for failing checks at an unchanged head through `.mergify.yml`'s `queue` action, only on that command (its merge-queue lifecycle docs; `requeue` is deprecated), so every such re-land was dropped and labelled `loop:dequeued` again (#2029).
- gatekeeper: `gate-record <head>` finds a gate step whose `paths` key it by its inputs as `local-ci` reuses one: by its inputs key on origin's record branches, on any tree, naming the tree and key the pass came from. It read such a step only on the head's tree, so a pass recorded on another tree with the same inputs read as no record and the verifier ran the step again. A step keyed by the tree keeps the tree match, and only origin's record branches count, as before (#2042).

## 0.1.5 - 2026-11-23

- gatekeeper: `loop.delegate_spec: false` restores owner-only specs and plans under `loop.delegate: all`: `approve spec|plan --by delegate` is refused, naming the key, and posts nothing; `check build` and `check merge` count no delegate's spec or plan record, with one line saying why; the delegate's go on a merge still counts. The key defaults to true, so a policy that doesn't set it keeps #1805's behaviour (#2018).
- gatekeeper: 0.1.5 is the first tag with #1872's no-gate `land` on a base with no merge queue, listed under 0.1.4 above, whose `gatekeeper-v0.1.4` tag predates it: read its upgrade note when moving from the 0.1.4 tag (#1872, #2026).

## 0.1.4 - 2026-11-23

- gatekeeper: `check stalled` judges every base, not only Mergify's: a PR `land` would take into a base it merges itself is listed while still open, and one into a base GitHub's merge queue holds while not in it; it also lists a PR whose newest verifier pass on its head is satisfied (or at the cap) but that still lacks its go or its `head_proof` record past `loop.stalled_after_hours` (default 4) since the later of its head's push and its newest verdict there, naming what is missing (`missing: go`); it reads the policy from the base and compares only the running code with the base's, so a worktree that edits or lags the policy files still judges; a PR it can't judge from this checkout (one stacked on another PR's branch, a base it can't fetch or whose policy is refused, a refused read) gets one `not judged` line, a last line counts them, and the rest are still judged (#1746).
- gatekeeper: under `loop.delegate: all`, `approve spec|plan <n> --by delegate` records the delegated approver's approval, under the owner's delegation, adds `approved:<point>` and lifts `needs-owner`; `check build` and `check merge` count it in place of the owner's record unless the PR touches `risk.critical_paths`. Without the setting it is refused. `approve breakglass` stays the owner's (#1805).
- gatekeeper: a `land --wait` that waits on a GitHub rate-limit reset resumes up to 3 minutes after it at random, not 1, so the lands that waited on one reset do not spend the fresh bucket in its first minute (#2000).
- gatekeeper: a cloud `land` after Mergify evicted a PR at an unchanged head posts a new `Queued for Mergify` record for the land-status workflow, rather than finding the old one and handing nothing over, since the eviction may have left `land: error` on that head (#2006).
- gatekeeper: behaviour change: on a base with no merge queue, `land` merges each landable PR on the verifier's record with no gate step. It runs no `loop.gate` or `gate_steps` command on the batch or on the base's new tip, reuses or asks for no recorded pass (a clone with no working tree no longer refuses a batch tree without one), publishes no `gate` status on main, and has no red-batch path left (no one-at-a-time retry, flake rerun, bare-base gate, eviction or `machine_exit` rerun); the `Landed` comment's `Gate:` line says `none at land, on the verifier's record of the head`. `check merge` waits only for the checks the base requires: a base that requires none waits for no aggregate `check` (fixes #349, where `check merge` held a PR `land` merged), and `ci: false` asks no `local-ci` pass. The verifier record, the owner's go and owner-only merges (`risk.critical_paths`, the levels), a `head_proof` and the base's required checks hold as before; the GitHub queue path is unchanged, and so is Mergify's hand-over but for one thing: on a Mergify base that requires no check, the hand-over at the end of `approve merge` and `record verdict` (which runs `check merge`) no longer waits for an aggregate `check`. Under `ci: false` an owner's break-glass still covers no required check, as before. The deprecated batch queue is gone: the `check queue` and `batch` verbs and the `Merge queue batch` proof. Upgrade note: `batch_queue` under `loop` and `land`'s `gate_on`, `cloud_gate_timeout_seconds` and `host_gate` now do nothing; a policy that still sets one parses, with one `ignored:` line on stderr naming it, so remove them at your next policy edit. `machine_exit` and `ci` still apply to `local-ci` (#1872).

## 0.1.3 - 2026-11-23

- Guidance: a known-red test gets a skip marker that links its issue, and the gatekeeper takes no expected-failures list.
- gatekeeper: `land --wait` asks GitHub only when what it waits on moved. Between two rounds it reads, every 30 s, only that: a land behind the landing lock reads the lock with one `git ls-remote` and makes no GitHub call until the lock moves past its holder's heartbeat (or stops beating for 15 minutes); a wait on a named PR's CI reads the base and the heads with one ls-remote and each head's check runs and statuses with an ETag (`If-None-Match`), which GitHub answers 304 at no quota while nothing changed, and runs the round again once a head, the base or a required check's state moved, or, for a land that left the free lock to an older waiter, that lock is freed, else after 15 minutes; it starts from what the round read, and a failed probe runs the round rather than ending the wait. The PR's `waiting` event and the land's place in the waiting order are still stamped every 5 minutes, by git push. `tests/test_land_wait_budget.py` counts the gh calls of one poll round of each wait state and fails above its budget (#1915).
- A cloud session's `land` with no merge queue merges over REST again. The proxy refuses `gh pr merge` as `non-200 OK status code: 403 Forbidden`, with no `HTTP 403`, which the GraphQL-refusal check now reads as a refusal; and the `land` status written just before the merge, which the proxy refuses, is now reported as not written instead of failing the land (#1917).

## 0.1.2 - 2026-11-22

- gatekeeper: `land: host_gate: false` makes `land` never run a gate on the host it runs on: a batch tree with no recorded pass, cloud or elsewhere, exits non-zero with `no cloud record for tree <t>` and starts nothing there, instead of falling back to a host gate (#1663).
- gatekeeper: `land --wait` spends less REST quota: `writer()` and `required_checks()` answers and a settled head's check runs are kept for up to 15 minutes (a head's commit statuses are still read every pass), the poll backs off from 300 s to 480 s while nothing changes, and `gh()` guards each call during the wait, waiting for the bucket's reset when fewer than 50 calls are left, or stopping with the reset time when that falls past the 2-hour ceiling (#1771).
- gatekeeper, upgrade note: a pack bump a cloud worker opens gets the `bot.<name>` fast path. Under a `branch` section a commit author with no GitHub account (a cloud worker's git identity) counts as the PR's author, as a committer with none already did; the head must still be this repository's own branch and every file match the section's `paths`. Such an exempt PR whose `apm.yml` changes only the `ref:` line of its `kzarzycki/agent-skills/engineering` dependency, to a release (a version, a range of one or the `engineering-v` tag, never a branch or a commit), the rest of the diff being the lock and generated files, needs no spec approval either; any other `apm.yml` change, and an exempt PR that leaves `apm.yml` alone (an updater's lock-only PR, a hand edit of a generated file), keeps the spec gate. A bump's branch is now `claude/ready-pack-bump-<tag>`, which a cloud session may push: before the next bump, change the policy's `bot.pack-bump.branch` from `pack-bump/` to `claude/ready-pack-bump-` and land it on the base, since the gatekeeper reads the policy from `origin/<base>` and the bump PR can't carry it; until then a `claude/ready-pack-bump-` bump goes through the full loop (#1800).
- gatekeeper: `approve merge` and a Mergify `land` work from a cloud session whose proxy refuses commit-status writes: the go's `Approved: merge` record, marked `Status: refused`, stands as the go on its head when written by a writer, and `land` hands over with `loop:queued` and a head-pinned `Queued for Mergify` record, which the new `land-status.yml` workflow turns into the `land` status (#1816).
- gatekeeper: the skill ships `mergify.yml`, the default Mergify queue for `land.queue: mergify`: a red batch is retried once, then split until only the failing PR leaves (`batch_max_failure_resolution_attempts: null`), and every batch runs on a draft PR from `mergify/merge-queue/`. A consumer copies it to `.mergify.yml` and gives its required check a step-level test `if` on that prefix, so a PR head runs only the cheap checks and each tree's tests run once, on its batch (#1821).
- gatekeeper: `approvals.py gate-record <head> [-- <command>]` says whether origin holds the gatekeeper's pass record of the gate (each `gate_steps` step), or of `<command>`, on the head's tree: exit 0 names the record branch, exit 1 names what has no record. A record is keyed by the tree and the command, so another tree or test list is never reused, and this clone's own record file never counts (#1822).

## 0.1.1 - 2026-11-22

- gatekeeper: `verdict` refuses an `Accepted on evidence:` phrase written inline in a `Manual:` line (a quote in prose, inline code or a fence takes nothing on evidence); verifier.md states the one-line form and the `Out of scope:` line, which blocks nothing (#1591).
- gatekeeper: `approve breakglass` and `breakglass-proof` record the owner's break-glass on one head with a red or missing required check, and `check merge` stops holding on that check while the record is current (#1722, part 1: the run-data proof and the refusals follow).
- gatekeeper: land verifies the break-glass proof from GitHub's run data (the failure on the head, its failed tests classified against main's runs, a re-run alone, a smoke run, earlier green runs) and leaves a verified PR unmerged for the owner's UI merge; `qualify` publishes the failed test ids as the `failed-tests` artifact and takes a `tests` input for the re-run (#1722, part 2).
- gatekeeper: no helper merges past the base's rules: `gh()` refuses the bypass flag and any REST merge field but the merge's own, the adapter's `merge` and `land` refuse any merge while a required check is red, pending or missing on the head, and a test asserts no script of the pack holds the bypass flag (#1722, part 3).
- gatekeeper: under `land.queue: mergify`, `approve merge` and `record verdict` each end by queueing the PR when `check merge` passes, and print what is missing otherwise; `check stalled` lists every open PR that has its go and a satisfied verdict but is neither queued nor merged (#1741).
- gatekeeper: behaviour change: session links now stay in squash bodies, PR bodies and comments. `land` merges with GitHub's default squash body (no `--body`, no REST `commit_message`) and edits no PR body or comment before a merge, an enqueue or a Mergify hand-over; `check merge` no longer names a text holding a session link, and the `commit-msg` verb is gone, so drop any hook that runs it (#1764).
- gatekeeper: a test pins that two successive merges of the base carry the old head's verdict (#1768).

## 0.1.0 - 2026-11-22

- gatekeeper: the first release, split out of `engineering`. The `gatekeeper` skill holds `scripts/gatekeeper.py`, its GitHub adapter `scripts/github_adapter.py` and the `scripts/approvals.py` shim, with their tests; it depends on no other package. `brief` and `release` leave it for the loop's own `scripts/loop.py` (#615).
- gatekeeper: a team that installs only the gatekeeper finds the policy it reads in this skill. `policy.md` holds every policy key with its type, default and an example block, and issue-tracker.md's settings block, which the loop's SKILL.md § Settings held; the gate's rules stay in the loop's SKILL.md § Approvals and proof. The helpers it loads from beside itself (`acceptance.py`, `events.py`, `folding.py`) and `events.md` move with it, and the omnigent-agents skill's driver is found by the host's install layout. Its references to the loop's role files no longer name them by file (#615).
- gatekeeper: a cloud session on a base without the merge queue and without `land.signed_squash_to` now lands over REST (`PUT pulls/N/merge`, squash, `sha` the gated head), which GitHub signs, so it needs no signing key; the adapter's `merge` takes this route whenever GitHub refuses GraphQL. A land that asks for `signed_squash_to` with no `ssh-keygen` installed is refused with that reason instead of a `FileNotFoundError` (#1712).
