# Policy

gatekeeper.md holds the gatekeeper's policy, a fenced `yaml` block under `## Policy`, which
`approvals.py` reads, so a team that takes only the gatekeeper writes no loop file; loop.md
keeps the prose for people and agents: why a path is critical, how to judge a finding, the
risk criteria in words. A project without gatekeeper.md may keep the block under loop.md's
`## Settings` for now: `approvals.py` reads it there with a deprecation line, and refuses a
project with both, since two sources of the bar would drift. `uv run --python '>=3.11' approvals.py check setup` is a consumer's gate on a pack upgrade: it reads the policy this way and
scans the repo's mise config and workflows for a pack script run without `uv run` (README § Upgrading the pack). `approvals.py` reads these files,
and issue-tracker.md, from the base's copy on `origin/<base>`, never the checkout's: the base the
PR a command acts on merges onto, the ref `land` builds on (`check`, `land`, `local-ci <pr>`,
`approve merge`, `brief`), else the default branch. `land` fetches the base before
it reads the policy (what it needs of the place it runs, its key, which drafts to ready) and reads it again after
its fetch under the landing lock, so a policy another land changed meanwhile decides the batch:
it places the land again (refused, the lock released, where the base now needs what the place it
runs lacks; signed with the key it now names), and a draft it readied that the new policy would not
ready goes back to draft. A failed fetch before the lock readies no draft. So a PR can't
loosen its own gate and a checkout behind its
base can't hold an old one: a working-tree copy that differs gets one line naming the file and
both commits, and only a checkout without that ref (no `origin`) reads its own, with a line
saying so. A PR that changes the gate is therefore gated, recorded and landed under the base's
gate, and its own applies from the next PR on. A key, section or value the pack has removed (such
as `loop.delegate`, `land.where` or `levels.<level>.merge: owner`) is a problem in the policy a change
writes, not in the one it is judged by: every read of the base's copy drops the key or section, or reads the
value as its replacement (`owner` as `approval`), with one `ignored:` line on stderr per run naming it, its issue
and the fix, and only `check setup` refuses it, in the working tree's copy, naming it, whatever the base sets. So a
PR that bumps the pack and deletes a removed key runs every loop step under the meaning it lands with, and a
policy that still sets one can't merge where CI runs `check setup` (#3428). The block is YAML because a person
reads and edits it by hand as `key: value` under section names, a list one item per line,
and it is typed (a boolean, a number and a list are each their own kind, so none is a
string the reader guesses at). A string needs no quotes unless YAML would read it otherwise:
one that starts with `*`, `&`, `!` or `[`, holds `: ` or ` #`, or reads as another type.
YAML 1.1, which PyYAML follows, reads `yes`, `no`, `on` and `off` as booleans and `1.10` as
the number 1.1, so `approvals.py` matches each value's type exactly and refuses, naming the
key, a value or name YAML read as something else: quote it. A value names a thing (a label,
a glob, a skill, a branch, a kind of spec), never a rule in words: which specs the policy
approves is a list of kinds, not a phrase such as `auto unless risk` whose meaning lives in
the reader, so a person reads the policy off the block and may name any part of it.
`approvals.py` refuses, naming the key, a section or key it doesn't know and a value of the
wrong type, and refuses a policy file without the block, so a mistyped setting is never read as
a rule nobody wrote.

The scripts read the block with PyYAML, the one package they need beyond the standard
library. Each declares it inline (PEP 723), so `uv run <this skill's folder>/scripts/approvals.py` installs it
into uv's cache on first use and nothing is installed by hand; uv comes with the project's
mise. Run with a bare `python3` that lacks PyYAML, a script exits with one line saying to
run it with `uv run`. They need Python 3.9 or later, except `check setup`, which needs 3.11 (it reads mise's TOML). Every key is optional:

```yaml
spec:
  # specs approved by policy, with no owner record; any other waits for the owner, but a migration
  # row its approved parent story covers, whatever this says (SKILL.md, Specs).
  # `auto: true` approves every spec, and by default the risk rule then holds the spec, not the merge
  auto:
    - bug
    - follow-up
    - sub-issue
    - paths:   # a spec labelled spec:paths whose PR stays inside these globs
        - mise.toml
        - docs/agents/**

loop:
  cap: 3
  gate: GATE_TIER=full mise run check:all   # the merge check, and the variables it sets
  local_ci_env:
    - GATE_TIER
  required: false
  forge_remote: fork   # the remote the forge's repo is on where a branch has no upstream (default: the current branch's upstream's remote, else origin)
  machine_exit: 78   # the gate's exit for "this machine isn't ready": local-ci refuses it as a machine fault
  short_seconds: 120   # a job expected to finish within this takes the host's short lane; 0 turns the lane off
  pre_land: python3 scripts/check_fork.py   # land's check of each PR against the base, before it batches them
  pack_staleness: refuse   # approvals.py exits 1 at start when its checkout is behind its upstream and the script changed there (default warn; omnigent_agent.py only warns)
  required_checks:   # checks that must be green on the head though the forge requires none (a base with no rules or protection, or a plan with no rules API); check merge and land hold the merge on one missing or not green, naming it. The list adds to the checks the forge requires (a name both give is one check) and never holds on the loop's own statuses (`loop:approvals`, `gatekeeper`, `land`); land reads it from the policy fetched under its lock; a blank name is refused
    - ci-tests
  stalled_after_hours: 12   # check stalled lists a verified PR still missing its go or record this long after its head's push (default 4)
  head_proof:      # the status land requires on each head, and the names its recording takes from the caller
    status: gate-ui
    env:
      - GATE_UI_TESTS

practice:
  plan: writing-plans

risk:
  verifier: true
  labels:
    - size:L
    - size:XL
    - area:billing
  paths:
    - .github/**
    - CODEOWNERS
  critical_paths:   # the `critical` level, whatever the labels and the verifier say; was merge_paths
    - src/orders/**

verifier:
  same_family: when_unavailable   # never (default), low, high, or when_unavailable (lands at any risk only when the verdict's Routes: record shows every other-family route off or unavailable at verifier start)

levels:   # what each level asks; the values shown are the defaults
  low:
    spec: policy
    merge: gates
    rerun: false   # false: the worker's record is the proof
  high:   # under `spec.auto: true` {spec: approval, merge: gates}
    spec: policy
    merge: go
    rerun: false   # true: the merge waits for an independent rerun of the head's selection (Independent rerun, below)
  critical:
    spec: policy
    merge: approval
    rerun: false

plan:
  labels:
    - size:XL

signoff:
  labels:
    - area:ios

bot:
  dependabot[bot]:
    paths:
      - uv.lock
      - "**/package.json"   # quoted: a leading * is a YAML alias
  renovate:                 # an updater under a person's token: named by its branch
    branch: renovate/
    paths:
      - uv.lock
  pack-bump:                # the engineering pack's bump, which a cloud worker can push
    branch: claude/ready-pack-bump-
    paths:
      - apm.yml
      - apm.lock.yaml
      - ".agents/**"
      - ".claude/**"        # every folder the pack sync writes its copies to

land:
  signed_squash_to: main
  allowed_signers: ~/.config/git/allowed_signers
  batch_wait_seconds: 600   # land waits up to this long before it merges, while another PR waits only on its required checks; default 0
  # wait: 4h30m             # deprecated: `land --wait`'s ceiling is derived from `timeouts.run` below; a set value still wins
  # queue: mergify   # land hands each landable PR to a Mergify merge queue (`.mergify.yml`, `approvals.py queue-config`'s render of this skill's mergify.yml) instead; refused with signed_squash_to
  # batch_size: 3    # with `queue: mergify`, the PRs per queue batch (1: one PR per entry); queue-config renders it and batch_wait_seconds (as the batch's wait) into `.mergify.yml`
  # queue: github    # the base's ruleset requires GitHub's merge queue: land hands PRs to it as it would anyway, and refuses the setting where the ruleset has no merge_queue rule

timeouts:   # every time limit of a run; the rest are derived from these (`gatekeeper.py timeouts` prints them)
  test: 60s   # one test: the project maps it onto its runner's per-test option in loop.md's `Affected tests:` command
  run: 60m    # one selection run, the queue's check included
  # file_budget: 5m   # optional: the most one test file may take in the nightly's durations (`durations --check`)
  # test_budget: 30s  # optional: the most one test may take there
```

| Section | Key | Value | Without it |
|---|---|---|---|
| `spec` | `auto` | a list of `bug`, `follow-up`, `sub-issue` and `paths` terms, or `true` for every spec (Approvals and proof) | every spec waits for the owner |
| `loop` | `cap` | a whole number (The cap) | the default |
| | `gate` | the merge check `local-ci` runs: a command, with any variables it sets in front (Adopting the loop) | `mise run check:all` |
| | `gate_steps` | the merge check as steps, in place of `gate`: a list of `name`, `command` (parsed as `gate` is), `where` (`any`; `host`: never run in a cloud session; or `linux`: only where `sys.platform` is Linux, a Linux host or a cloud session, never macOS) and optionally `paths`, globs of the files the step reads, matched on the full path as `paths` are, so its pass is reused on any tree whose files under them are the same, and optionally `on_demand: true`, a step `local-ci` and `local-ci --record` skip, saying so, and `land` never needs, which runs only when named (`local-ci --record --step <name>`) and is keyed, recorded and reused as any step: a check too costly for every PR, refused on every step, since the gate would then have no step (#2295); each step's pass recorded and reused by itself (Adopting the loop) | the one `gate` command; a step without `paths` reads the whole tree |
| | `local_ci_env` | the environment variables the check reads, cleared for its run unless `gate` sets them (Adopting the loop) | none |
| | `gate_exclude_hosts` | the hosts of loop.md's `Placement: hosts:` that keep priority for other work: `local-ci --place` never runs a gate on one | none |
| | `forge_remote` | the remote the forge's repo is on, read from origin's default branch, never a PR's own copy, and only where the current branch has no upstream (the branch's upstream's remote wins, `git rev-parse --abbrev-ref @{u}`): `local-ci`, `land`, the events and `omnigent_agent.py claude-cloud-run` fetch, push and read policy from it | `origin` |
| | `machine_exit` | the gate's exit that means the machine isn't ready (a locked screen, low disk), such as 78: `local-ci` refuses it as a machine fault (`approvals.py`'s docstring); `land` runs no gate, so it reads none | every non-zero exit is red |
| | `short_seconds` | a whole number of seconds: a job expected to finish within it takes the host's short lane instead of the heavy slot, and `0` turns the lane off (Rules, One heavy gate per host slot) | `120` |
| | `required` | `true` holds a PR with no loop trail (no verifier review, claim, `Approved: spec\|plan` record, `loop:*` label, revert line or bot exemption; a bare `approved:spec` label is none): `land` never takes it and `check merge` exits 1; `false` lets a person work outside the loop and merge such a PR their usual way: `land` still refuses it, and `check merge` exits 4, which the `loop:approvals` status maps to success, or 1 while a risk rule (`risk.paths`, `risk:high`) holds it until a person adds `approved:merge` after the head's last push (Approvals and proof). It replaces `opt_out`, inverted, which `check setup` refuses (#3183) | `true` |
| | `pre_land` | a check `land` runs for each PR before batching it, parsed as `gate` is, from the base's tree with `LAND_HEAD` and `LAND_BASE` set, such as one refusing a branch forked before a restructuring; non-zero leaves that PR out of the batch with one comment per head holding its output, and it stays ready; `check merge` runs it too, as a wait, so it never calls clear a PR `land` would leave out (`approvals.py`'s docstring says how) | no check |
| | `head_proof` | `status`, a commit status `land` requires on each head, and `env`, the variables `local-ci --record --head-proof` takes from the caller for that run, both required (Approvals and proof) | no head proof is asked |
| | `rerun_pusher` | the account whose push of a rerun record counts as the CI's rerun (Independent rerun, below), such as `my-ci-app[bot]` | `github-actions[bot]` |
| | `session_field_id` | the issue `Session` field's REST id, which `check setup` records, so a claim from a cloud session sets the field where no issue holds a value yet | none |
| | `stalled_after_hours` | a whole number of hours: `check stalled` lists an open PR whose newest verifier pass on its head is satisfied (or at the cap) but that still lacks the go its rating asks or the `head_proof` record, once both its head's push and its newest verdict on that head are more than this long ago, with neither coming in, naming what it misses (`missing: go`, `missing: record`) | `4` |
| `mutate` | `inconclusive_exit` | a whole number from 1 to 255: the exit a test command returns for "setup failed, no verdict", which `mutate.py` reports as an inconclusive patch (never killed) and exits 3 for; the project's test command exits with it when its device or build setup fails (verifier.md, Mutation-check the new tests) | `75` |
| `select` | `unkeyed`, `build_inputs` (globs of the project's build inputs: source dirs, build files, dependency locks, toolchain pins), `non_product` (globs of config no build or test reads, non-product as `docs/*` is, so a docs and config diff selects no suite; a `build_inputs` glob or a check's `paths` still wins, #2511) and `checks`, a list of `paths` and `command`, each command in one row only (a policy naming one twice is refused); all optional, and `checks` does nothing without `build_inputs` | `unkeyed` is a list of checks, each a `gate_steps` step's `name` or `command`, or `gate`'s command: checks that read what no record key covers (a live service, a credential that rotates, the host itself), so the same tree can give another result. `local-ci`, `local-ci --record` and `land` run a listed check every time and never reuse its pass, and `queue-select` prints it for every queue batch; `local-ci <pr>` without a run names it as the step to run. `build_inputs` cuts `affected-tests` and the narrowed gate (`local-ci --record --base`) by build input before the `Affected tests:` command runs: a change with any build input runs that command; one whose every file is non-product (matching no `build_inputs` but the pack's set `docs/*`, `*.md`, `.agents/*`, `.claude/*`, `apm.yml`, `apm.lock.yaml`, or a check's `paths`) skips it and runs each check whose `paths` it touches, none passing at once, so a docs, skills or pack-bump change skips the build and the suites; such a narrowed record's command names the checks it ran (`select.checks: <command>...`, or `none`). The change is the head's commits since the base: `local-ci <pr>`, `land` and the merge queue read the PR's head from any checkout, and a checkout with uncommitted or untracked changes, or a diff git can't list, runs the `Affected tests:` command (`local-ci --record` is then refused, as on any checkout with changes). A moved file counts under both its names. A file matching neither, `gatekeeper.md` and `loop.md` count as build inputs, since a path whose effect on the build is unclear tests; a project whose tests or build read a file under `docs/`, `.claude/` or `.agents/`, or any `.md`, lists it in `build_inputs` | every step's pass is reused on its key, and every change runs the `Affected tests:` command; `select` without `build_inputs` cuts nothing |
| `select` | `whole_suite` | globs of the `build_inputs` whose change selects the whole test root (a root conftest, the runner's config, a lockfile, the toolchain pins), never a source dir the `Affected tests:` command narrows. `affected-tests` runs no test for a change touching one: it says `whole suite selected; CI runs it` and exits 0 (still running the `select.checks` the rest of the change touches), and `local-ci --record` records that pass keyed `select.checks: [<command>...] ci`, the record `land`, `check merge` and the verifier start read for the head's tests; the merge queue or required check runs the suite, sharded (`shards`). `affected-tests --local` runs it here (#2621) | `affected-tests` runs the selection here, as before |
| `select` | `shards` | a whole number of at least 1: how many disjoint shards a whole-suite selection splits into, balanced by the durations the last full run recorded, each shard run as its own job by the project's CI and recorded as its own pass keyed by the tree and the shard's command; the run passes when every shard has a pass on the tree. Only a whole-suite selection splits (a build input changed, over half the suite, the nightly), or one whose estimate, the sum of its items' recorded seconds (an unrecorded item at the mean of the recorded ones), is over `timeouts.run`; a narrow selection under it never does, and with no recorded durations there is no estimate. `approvals.py shards --suite <file> [--selection <file>] [--whole] [--durations <json of seconds per item>]` prints the split (one `# shard i/n` block each; a count above the items is capped). A CI job for shard `i` runs `approvals.py shards ... --record <head> --shard <i> --command <cmd>`: it runs `<cmd>` with the shard's items as its last arguments, on the checkout at `<head>`, and on exit 0 pushes the shard's pass as R1's record branch (the same record `local-ci --record` pushes, keyed by the tree and the shard's command). The gate asks `approvals.py shards ... --passed <head> --command <cmd>`, which exits 0 only when every shard has that pass. The project maps a shard onto its runner here and in its CI | `1`: one selection, one runner, as before |
| `select` | `build_inputs_in_queue` | `floor` or `full`: what the merge queue's selection does with a build input (#2445). `floor` (default): the other changed files' tests, plus, for a `uv.lock` the project's selector can read, the tests that import a package whose version moved; other build inputs add nothing in the queue, and a nightly workflow that also triggers on a push to main touching a `build_inputs` path covers them after the merge (`timeouts --check` fails when that workflow, marked `# timeouts: nightly`, lists other push paths). `full`: a build input selects the whole suite, as before, and `land` hands that PR over with `loop:solo`, which the rendered `.mergify.yml`'s `solo` queue rule (`batch_size: 1`) takes, so it is tested and merged in a batch of its own; a `Gate: full` or selector-less project's PRs all are | `floor` |
| `practice` | `intent`, `spec`, `plan`, `build`, `review`, `land` | the skill that fills that stage (Practice) | the stage's default |
| `risk`, `plan`, `signoff` | `always` (`true` or `false`), `labels`, `paths`, and in `risk` `verifier` | a rule (Approvals and proof); `plan` has no `paths`, since a plan comes before the change | no rule |
| `risk` | `critical_paths` | globs matched on the PR's files, as `paths` are: a PR touching one rates `critical` (Approvals and proof); `merge_paths` is its deprecated name, read with a `deprecated:` line, and both set is refused | nothing rates `critical` |
| `verifier` | `same_family` (`never`, `low`, `high` or `when_unavailable`) | when a verdict from the author's own family may land (#609, #3132): a heading naming `same-family`, or whose family is that of the PR body's `Impl:` signature, or none: for `never`, `low` or `high`, the highest risk level at which it may land (`check merge` and `land` refuse above it, naming the setting); for `when_unavailable`, it lands at any risk level only when the verdict's `Routes:` record (written by the verifier start into `<report>.routes` and carried by `record verdict`) shows every other-family route from the setup's `${XDG_CONFIG_HOME:-~/.config}/engineering-loop/host` (`verifier_routes`, default `codex, gemini, claude`) as `off` or `unavailable` at verifier start, refusing otherwise and naming the route that was available | `never`: a same-family verdict lands at no level |
| `incubating` | `append_paths` (globs of existing files a feature may only append lines to), `waive` (any of `evidence`, `proof_run`, `verifier`, `full_gate`, `coverage`) | what an eligible `incubating` PR stops owing (Approvals and proof, Incubating) | the mode is off; with the section and no `waive`, all five |
| `levels` | `low`, `high`, `critical`, each with `spec` (`policy` or `approval`), `merge` (`gates`, `go` or `approval`; `owner` is gone, #3181: rename it to `approval`; the base's copy reads it as `approval` until then) and `rerun` (`true` or `false`) | what a change rated at that level needs (Approvals and proof); `approval` asks an explicit approval by someone, never a bot: a record and `approved:spec` (spec), or a go on the head (merge), and no `approved:merge` label stands in for it into the default branch; a key left out keeps its default. `rerun: true` makes `check merge` and `land` wait for an independent rerun of the head's selection (Independent rerun, below) | `low` {policy, gates}; `high` {policy, go}, or under `spec.auto: true` {approval, gates}; `critical` {policy, approval}; `rerun` false at every level |
| `bot.<login>` | `paths`, and `branch` (a head-branch prefix) to name an updater by its branch instead | a bot whose PR needs no verifier review (Approvals and proof); under `branch`, a commit author with no GitHub account (a cloud worker's) counts as the PR's author, a pack bump whose files match a released stable `engineering-v<ver>` tag byte for byte (`exempting()`'s `pin_target` path, not other packs or `-dev` tags) needs neither the commit-author check nor the move check and also waives needing a linked issue, and a PR whose `apm.yml` changes only `ref:` lines of its `kzarzycki/agent-skills/<pack>` dependencies (one or several), each to a release of its own pack (a version, a range of one, or that pack's own `<pack>-v<ver>` tag including `-dev` and legacy `-next`, never a branch, a commit, or another pack's tag), the rest of the diff matching `paths`, needs no spec approval either (a pack bump) | every PR needs one |
| `land` | `signed_squash_to` and `allowed_signers`, set together or not at all; `needs` (a list of capability tags the place `land` runs must offer, such as `env:loop-work`; no `where`: it is gone, #3133, and `check setup` refuses a working-tree policy that sets it), `signing_key_env`, `merge_queue`, `merge_commit_heads` (a list of fnmatch patterns over head branch names, such as `sync/*`), `batch_wait_seconds` (a whole number of seconds, 0 or more; under `queue: mergify` also the queue batch's wait), `batch_size` (a whole number, 1 or more: the Mergify queue's PRs per batch, 1 for one PR per entry), `wait` (deprecated: a duration such as `4h30m`, which still overrides the ceiling `timeouts` derives, with a `deprecated:` line) and `queue` (`mergify` or `github`) | for a repo that trusts only commits its maintainers sign, the branch and the allowed signers file: `land` then squashes and signs the PR in the checkout instead of merging it on GitHub; `needs` is what `land` asks of the host or cloud route it runs in (default none: any host or cloud session lands, with no `land` section on a base whose ruleset requires GitHub's merge queue; see Capability tags below), and in a cloud session a repo with `signed_squash_to` signs with the key in the variable `signing_key_env` names, which must be in the allowed signers, never the session's own, and lands a PR there only with `merge_queue: false`, since REST can't say whether the base requires a merge queue (`approvals.py`'s docstring says how); a base whose ruleset requires GitHub's merge queue needs no key there, since GitHub merges and signs; `batch_wait_seconds` makes `land`, holding the lock, wait up to that long before it merges the batch while another open PR into the same base is held by nothing but its required checks still running (the proofs and any owner go already hold, and a PR whose required check no workflow will run, a conflicting one or a readied draft whose workflow lacks `ready_for_review`, never counts), and each such PR whose checks turn green in that time joins the batch; its wait and who joined are printed and shown on the `Landed` comment's `Batch:` line, and `land` of named PRs only never waits; `land --wait` waits in all for the ceiling `timeouts` derives (below), or `wait` where a project still sets it, whatever the lock's own staleness (2 hours); a wait that reaches it leaves the event `waiting` for a PR a queue or its running checks still move, else `needs-owner`; no gate runs at `land`, on the batch or on the base's new tip: a PR merges on the verifier's record on its head (#1872), and the old keys `gate_on`, `cloud_gate_timeout_seconds` and `host_gate` are ignored, each with one `ignored:` line on stderr; it is optional, so it needs no signing keys; `queue: mergify` names a Mergify merge queue as the base's queue, on a base whose rules require no GitHub merge queue (they win): `land` posts the `land` status on each candidate's head and adds `loop:queued`, which the repo's `.mergify.yml` queue conditions read (they also exclude a PR carrying `loop:hold`, which `land` never hands over), and Mergify tests and merges (below), with no lock and no signing key, so a cloud session lands too (where its proxy refuses the status write, `land` comments a `Queued for Mergify` record naming the head instead, and the repo needs `.github/workflows/land-status.yml` to post `land` from it); the repo's `.mergify.yml` is `approvals.py queue-config`'s render of this skill's `mergify.yml`: the template with the `land` batch keys above and the `checks_timeout` `timeouts.run` sets (`gatekeeper.py timeouts --mergify` prints the same file), and `gatekeeper.py timeouts --check` (exit 1, one line) or `check setup` says when its `checks_timeout` is out of step (read it when setting the queue up: its comments say what each key does), which retries a red batch once, then splits it until only the failing PR leaves (`batch_max_failure_resolution_attempts: null`), and tests every batch on a draft PR from `mergify/merge-queue/`; a repo runs its tests once per tree by giving its required check's job a test step with the step-level `if: startsWith(github.head_ref, 'mergify/merge-queue/')`, never a job-level `if`, since a skipped required check never reports, so the PR head's run does only the cheap checks and still reports success, and `land` reads nothing more than that green check on the head; in a repo with a merge queue and free CI minutes, gate in the queue only instead (the header of mergify.yml lays it out): the gate's job gets that `if` at job level, so it runs only on `mergify/merge-queue/` heads and a PR head shows it skipped, the base's ruleset drops the gate from its required checks (a skipped required check never reports, so Mergify would never queue the PR), and the queue rule adds `merge_conditions: [check-success = <gate>]`, which differs from `queue_conditions`, so Mergify always tests on a draft PR and never in place; its undo adds the required check back, drops the job-level `if` and drops `merge_conditions`; keep the step-level variant in a repo that pays for CI minutes or whose queue rejects often, since there a PR head's run catches what the queue would reject; either way the supervisor sends a dequeue back to the lead that owns the PR, with its failing check, job and tests, and counts the queue's rejections; `approve merge` and `record verdict` each end by that hand-over when `check merge` passes (else they print what is missing and queue nothing), and `check stalled` lists each open PR with its go and a satisfied verdict that is neither queued nor merged (exit 1), so a land that was stopped or died is noticed, and also each verified PR that has waited past `loop.stalled_after_hours` for a go or record it lacks, naming what is missing (on any base: one `land` merges itself is listed while still open, one GitHub's merge queue holds while not in it, and a PR it can't judge from this checkout, such as one stacked on another PR's branch, gets its own `not judged` line and stops no other, and leaves the exit as it is: exit 0 with `not judged` lines means those PRs were not judged, not that none is stalled; a checkout's own edit of the policy files changes nothing, since the base's are read); with `signed_squash_to` it is refused, since GitHub signs Mergify's merges; `queue: github` records that the base uses GitHub's own merge queue: where the base's rules carry a `merge_queue` rule `land` hands PRs to it exactly as without the setting, and where they carry none `land` and `check stalled` refuse it, naming the missing rule, since `land` would then merge each PR itself while the policy says a queue does | GitHub merges, on a host, or in a cloud session on a base whose ruleset requires the merge queue; no wait for `batch_wait_seconds`; a PR whose head matches `merge_commit_heads` lands with `gh pr merge --merge --match-head-commit`, keeping the head's ancestry (an upstream-sync PR needs it), and every other PR is squashed as before; `land` prints each PR's method, and a match with `signed_squash_to` set is refused, since a signed squash has no merge-commit form |
| `timeouts` | `test` and `run`, and the optional `file_budget` and `test_budget` (the time one test file's total and one test may take in the nightly's durations: `gatekeeper.py durations --check <durations.json> [--tests <durations-tests.json>]` prints the slowest and exits 1 with a line naming each file or test over its budget, its time and the budget; `durations --record <log> --out <file> --tests-out <file>` writes both files; unset, nothing is checked), each a duration of days, hours, minutes and seconds in that order (`90s`, `60m`, `4h15m`); a malformed one is refused, naming the key | every time limit of a run, from one place, so raising one moves the others with it: `test` is one test's, which the project maps onto its runner's own per-test option in loop.md's `Affected tests:` command (no runner is named here); `run` is one selection run's, the queue's check included. Derived from `run`: the Mergify queue's `checks_timeout` (`.mergify.yml`, rendered as above), a CI job's `timeout-minutes` (`run` in whole minutes, for the templates that render workflows) and `land --wait`'s ceiling, the queue's checks timeout plus a margin of one more run (the batch ahead of the PR, or the one retry of a red batch). `affected-tests` stops a run still going at `run` and exits 124 with one line naming the budget, the selection's size where it knows it (the whole suite under `Gate: full`; else unknown, with the count of changed files) and that it ran unsharded; a timeout is never a test's failure: a GitHub queue removal red only by `TIMED_OUT` checks counts for nothing, and a Mergify dequeue its own queue check run, red, calls a timeout is queued again, evicting no one (a refused queue command leaves `loop:dequeued` for the next land). `gatekeeper.py timeouts [--json]` prints every derived limit, and `timeouts --check` reports each one out of step (#2445): a workflow job whose `timeout-minutes` carries the comment `# timeouts.run`, the variable loop.md's `Wall-clock variable: <NAME>` line names (seconds), a hand-set `land.wait`. `affected-tests` estimates a run it can list (the whole suite) from `.qualify/durations.json` (`GATE_DURATIONS`; the nightly writes it with `durations --record`, the file `shards --durations` reads): recorded seconds over `GATE_WORKERS`, plus `GATE_SETUP_SECONDS`, the longest shard's under `select.shards`; over 80% of `run` it exits 124 in one line naming the estimate, the budget and the cause, with no durations it says so and runs. Each run appends its estimate and actual time to `.qualify/gate-runs.jsonl`, and `durations --report` flags drift over 25% | `test: 60s`, `run: 60m`: a 1 hour queue timeout, 60-minute jobs and a 2 hour `land --wait` |
| `breakglass` | `max_age` (`7d` or `12h`), `max_commits`, `smoke` (a command, as `gate`), `earlier_runs`, `artifact`, all optional | the windows of the break-glass proof (breakglass.md); only a person's status and record count, never a bot's | `7d`, `20`, the `gate`, `2`, `failed-tests` |
| `adapters` | `tracker`, `forge`, `evidence` | the adapter each of the gatekeeper's ports runs on, by name: `github`, `gatekeeper.py`'s own (`github_adapter.py`), is the one it ships, and a name no adapter has is refused, naming it (`gatekeeper.py`'s docstring) | `github` |

issue-tracker.md holds its label and board facts in a block of the same form under its own
`## Settings`, read by `approvals.py` (`label_names`), `labels.py` and `board.py`, refused the
same way; its Never on GitHub stays prose. Each section's values are strings:

```yaml
components:
  # a component, bare or in full: its label's description
  billing: invoices and payment runs.

categories:
  ops: runbooks and alerts.

labels:
  customer-reported: filed from a support ticket.

renames:
  # old label: new label
  frontend: area:web

board:
  # loop column: the board's column
  Build: In progress
```

| Section | Key: value | Without it |
|---|---|---|
| `components` | a component (`billing` or `area:billing`): its description | no `area:` label |
| `categories` | an extra category (`ops` or `kind:ops`): its description | the loop's categories only |
| `labels` | any other label, in full: its description | none |
| `renames` | an old label name: its new one (issues.md, Labels) | the loop's own renames only |
| `board` | a loop column: the board's column (github.md, Board) | each column keeps its own name |

## Where each setting lives

Two places hold what the loop depends on, and they are different settings: the repository's own, which
only GitHub's settings change, and the policy's, which `docs/agents/gatekeeper.md` holds. `approvals.py
check setup` prints its findings under the same two group names, in the same words. One line each: what
it does, and what happens when it is off.

### on GitHub

- Required status checks (a ruleset's or a branch protection's): `land` and `check merge` hold a PR until each is green on its head; off, they ask CI for nothing but what `loop.required_checks` lists.
- A `merge_queue` rule on the base's ruleset: `land` hands each PR to GitHub's merge queue; off, `land` merges each PR itself (or hands it to Mergify under `land.queue: mergify`), and `land.queue: github` is refused.
- `allow_auto_merge` (Allow auto-merge): when off, `land` queues a PR through auto-merge where GitHub refuses it GraphQL (a cloud session), and GitHub refuses that while Allow auto-merge is off, so `land` exits 1 on the PR: turn on Allow auto-merge in the repo's settings to let it queue.
- `delete_branch_on_merge` (Automatically delete head branches): the remote branch goes when `land` merges the PR, since `land` deletes none; off, merged branches stay on the remote.

### in docs/agents/gatekeeper.md

- `spec.auto`: the kinds of spec that pass with no owner approval; off, every spec waits for the owner.
- `loop.required_checks`: checks that must be green on the head though the forge requires none; off, only the checks the forge requires are held.
- `loop.required`: `false` lets a person work outside the loop, and `land` then refuses a PR with no loop trail, leaving its author to merge it, while `check merge` exits 4 on it (1 while a risk rule holds it without a person's `approved:merge`); `true` (the default), every PR goes through the loop.
- `loop.gate`: the merge check `local-ci` runs; off, `mise run check:all`.
- `levels.<level>.merge` and `levels.<level>.spec`: what a change at that risk level needs of the merge and the spec; off, the defaults (`low` gates alone, `high` a go, `critical` the owner's go).
- `levels.<level>.rerun`: `true` makes the merge wait for an independent rerun of the head's selection (Independent rerun, below), and `check setup` warns when no workflow records one; off, the worker's record is the proof.
- `verifier.same_family`: the highest risk level at which a verdict from the author's own model family may land; off, `never`.
- `land.queue`: which queue merges the base's PRs (`github`, or `mergify`); off, `land` follows the base's rules, and merges each PR itself where they carry no queue.
- `land.merge_queue`: `false` tells a cloud session the base requires no merge queue, which a signed squash there needs; off, `land` signs no squash there, since REST can't say.
- `land.signed_squash_to`: `land` squashes and signs the PR in the checkout instead of merging on GitHub; off, GitHub merges.

The other keys of the block, by section (each is described in this file, under its own heading or in the table that names it; off, the key's default holds):

- `loop.` `cap`, `local_ci_env`, `gate_exclude_hosts`, `gate_steps`, `machine_exit`, `forge_remote`, `short_seconds`, `pre_land`, `head_proof`, `pack_staleness`, `stalled_after_hours`, `rerun_pusher`, `session_field_id`
- `mutate.` `inconclusive_exit`
- `practice.` `intent`, `spec`, `plan`, `build`, `review`, `land`
- `risk.` `always`, `labels`, `paths`, `verifier`, `critical_paths`, `merge_paths`
- `incubating.` `append_paths`, `waive`
- `plan.` `always`, `labels`
- `signoff.` `always`, `labels`, `paths`
- `bot.<login>.` `paths`, `branch`
- `land.` `allowed_signers`, `needs`, `signing_key_env`, `merge_commit_heads`, `batch_wait_seconds`, `batch_size`, `wait`
- `select.` `build_inputs`, `non_product`, `checks`, `unkeyed`, `shards`, `build_inputs_in_queue`, `whole_suite`
- `timeouts.` `test`, `run`, `file_budget`, `test_budget`
- `breakglass.` `max_age`, `max_commits`, `smoke`, `earlier_runs`, `artifact`
- `adapters.` `tracker`, `forge`, `evidence`

## Capability tags: `land.needs` and the environment's offers

A repo declares what a step needs, never where it runs. `land.needs` is a list of positive capability tags the host or
cloud route running `land` must offer; an empty or absent list matches every host and cloud route. A tag is
`<namespace>:<name>` (namespace `^[a-z][a-z0-9-]*:`, name `[A-Za-z0-9._-]+`), an open vocabulary: the matcher checks the
syntax and set inclusion, never a closed list. A tag with no namespace is refused when the policy loads (and in an offers
value), naming it and the format. The standard namespaces:

| namespace | meaning | examples |
| --- | --- | --- |
| `os:` | operating system; every environment offers its own, detected | `os:linux`, `os:macos` |
| `tool:` | a required toolchain | `tool:xcode` |
| `device:` | attached hardware or a simulator | `device:phone` |
| `login:` | an interactive or session login | `login:browser` |
| `secret:` | a credential or signing key available | `secret:signing-key` |
| `net:` | network reach | `net:forge-direct`: forge API writes with no proxy that refuses them (a cloud session's does) |
| `env:` | execution-environment clearance | `env:loop-work`: cleared for autonomous loop work and landing, left off a host that serves production |

The environment's offers are in the host config file, `${XDG_CONFIG_HOME:-~/.config}/engineering-loop/host` (`key = value`
lines, `#` comments, the first line of a key wins; tag lists comma- or space-separated):

```ini
host_name = worker-1                        # this host's name: LOOP_HOST_NAME, else this, else the short hostname
offers = env:loop-work, net:forge-direct    # this host's offers
offers.owner/repo-a = net:forge-direct      # this host's offers for one repo (a production host for it)
host.worker-1.offers = os:linux, env:loop-work, net:forge-direct         # fleet entries, for refusals and match-hosts
host.mac-1.offers.owner/repo-a = os:macos, tool:xcode, net:forge-direct
cloud.claude-cloud.offers = os:linux, env:loop-work                      # a cloud route (LOOP_CLOUD_KIND, default claude-cloud)
```

On a host, the first present of `offers.<owner>/<repo>`, `host.<host>.offers.<owner>/<repo>`, `offers` and
`host.<host>.offers` is the complete list (plus the host's own `os:` tag; an empty value offers only that). With none, or
no file, the defaults are `os:<platform>` and `net:forge-direct`, never `env:loop-work`, so an unconfigured host fails
closed for a repo that needs it. In a cloud session (`CLAUDE_CODE_REMOTE=true`) `cloud.<kind>.offers` is the list (plus
`os:linux`); without it the defaults are `os:linux` and `env:loop-work`, never `net:forge-direct`. A malformed tag in any
offers key, or a host config that exists and can't be read, is refused naming the file, key and value; an absent file uses
the defaults. Where a step needs nothing, the file is not read.

`land` refuses (exit 1, before any PR is read, and again under the landing lock on the fetched base's policy) where a
need is not offered: `land needs env:loop-work: host mac-1 lacks env:loop-work (host.mac-1.offers.owner/repo-a in
<file>); matching environments: worker-1, claude-cloud`. Migrating the retired `land.where`: `cloud` (avoid a production
host) becomes `needs: [env:loop-work]`, with `env:loop-work` offered by the allowed worker hosts and left off the
production ones; `host` (a cloud proxy refuses the merge write) becomes `needs: [net:forge-direct]`; `both` is no `needs`.
`gatekeeper.py match-hosts` lists the configured environments that match, and `omnigent_agent.py` places a lead there
(omnigent-agents).

## Loop settings

loop.md's `## Loop settings` holds every value a script reads (`approvals.py`, `acceptance.py`, `loop.py`,
`omnigent_agent.py`, the heavy-run hook) as one fenced `yaml` block, read by one loader (gatekeeper.py's `loop_setting`,
which parses it as the policy block is parsed: the same YAML reader, the same refusals), so a script reads no line of its
own. The prose sections of loop.md stay prose: an agent reads them, and so it reads `Standing decisions:`,
`OMP worker profile:` and `Cloud verifier:`, which no script reads. The heading is not `## Settings`, the
deprecated place for the policy, so a loop.md may hold both and gatekeeper.md's policy is read as before.

```yaml
affected_tests: mise run check-affected
test_report: .qualify/junit.xml
gate: full
gate_base: LOOP_BASE
gate_cost:
  cores: 4
  gb: 8
  reserve_gb: 2
wall_clock_variable: SELECT_SECONDS
acceptance:
  tests: mise run acceptance --
  budget:
    spec: 10
    nightly: 90
cloud_worker:
  agent: claude-cloud
  gate: test
  env: agent-skills-dev
placement:
  hosts: [box, mac]
lead_autocompact: 200k
tools:
  worker: [WebFetch, github]
  verifier: full
verifier_session: reuse
orchestration_backend: omnigent
```

Every key is optional, and without it its default applies. A key the block does not name is refused, naming it (with the
key it probably meant): a misspelt key is never read as no setting. So is a value of the wrong type.

| Key | Value | Default, and who reads it |
|---|---|---|
| `affected_tests` | the command that selects and runs the tests a change affects, plus the project's cheap lint and type checks (the old `Affected tests:`) | none: the worker runs `test:changed`; `approvals.py affected-tests`, the queue's batch check, `rerun-tests` |
| `test_report` | where that command writes its JUnit XML report, relative to the checkout's root (`Test report:`) | none; `rerun-tests` |
| `gate` | `full`: the opt-out of narrowing, a batch check runs the full check (`Gate: full`) | narrowed where `affected_tests` is set |
| `gate_base` | the variable the selection reads its base from, a name (`Gate base:`) | `GATE_BASE`; `approvals.py`'s gate environment |
| `gate_cost` | `cores`, `gb` (both above 0) and optional `reserve_gb`, numbers: what one run of the heaviest gate costs (`Gate cost: 4 cores, 8 GB, reserve 2 GB`) | none: a third of the cores; `heavy` slots |
| `wall_clock_variable` | the variable the wall-clock limit is set in, in seconds (`Wall-clock variable:`) | none; `timeouts --check` |
| `acceptance.tests` | the command that runs one spec's checks (`Acceptance tests:`) | `acceptance.py`; `loop.py brief` |
| `acceptance.budget` | `spec` and `nightly`, minutes (`Acceptance budget: 10, 90`) | 10 and 90; `acceptance.py` |
| `cloud_worker` | `none` (workers stay on hosts), or `agent`, `gate` and `env`, each optional (`Cloud worker: <agent>, gate <task>, env <name>`) | `claude-cloud` with the policy's gate; `omnigent_agent.py`, the heavy-run hook |
| `placement` | one value: `same machine`, `CI`, or `hosts:` with a list of host names (`Placement:`, and the older `Verifier hosts:`) | `same machine`; `omnigent_agent.py`. One value for every role; a value per role is a later change (#2831) |
| `lead_autocompact` | a size from 100k to 1M (`200k`) (`Lead autocompact:`) | none; `omnigent_agent.py` |
| `tools` | `worker` and `verifier`: `full`, or the tools and MCP servers a role needs beyond the lean set (`Worker tools:`, `Verifier tools:`) | the lean set; `omnigent_agent.py` |
| `verifier_session` | `reuse` or `fresh` (`Verifier session:`) | `fresh`; an agent reads it (lead.md) |
| `orchestration_backend` | `native`, `omnigent` or `herdr-link` (`Orchestration backend:`) | `native`; an agent reads it (orchestrating-agents) |

In `tools` only the scalar `full` means every tool; a list names additions to the lean set (an item `full` names a tool or server called `full`), so `[full]` is lean plus that name, unlike the old single-word line `Worker tools: full`, which means every tool.

Where a loop.md has no block, the lines above keep their meaning, each read as it always was, so an existing loop.md
changes nothing. Where it has a block, a key may still be set as its old line when the block does not name it, but a key
set in both is refused, naming the key. `approvals.py loop-migrate [<loop.md>] [--write]` writes the block from the old
lines: it prints the file with each script-read line replaced by one `## Loop settings` block before the first
`## ` heading (prose, and the lines no script reads, stay; a `Cloud worker: none` reason becomes a comment), or
rewrites the file with `--write`. It reads the result back and refuses, naming the key, unless every value reads the same.

## A PR head's lint

A project's `docs/agents/gatekeeper.md` (its `gate` comment, a "runs nothing" line about a PR head) states what a PR head runs. Where it says a PR head runs no check, or only what a gate record skips, rewrite it to the rule of engineering-loop's R1: every PR push runs lint and format checks on its changed files, with no tests and no build, in a separate always-on `lint` job that is a required check, and only the tests run once per tree, in the queue. A gate record skips lint only when it shows lint ran on that tree. `queue-only-ci.yml` is the job's shape, and the cost is about 1 minute of Actions time a push (#2687).

## Independent rerun

A record (`loop-gate/<tree>-<key>`) proves a run of a command on a tree, not who ran it: workers share one forge
account, so a record branch pushed by hand counts for as much as one the gatekeeper pushed. For a change rated at a
level with `rerun: true` (off by default at every level; a repo with a workflow that pushes the record turns it on for `high` and `critical`), a red the nightly finds is found too late, so its merge
needs its selection run again where the worker has no control. The rule in inputs and results:

- **Input:** the head's tree, and origin's records on it made by `local-ci --record --rerun`, which runs the
  `Affected tests:` selection against `--base`, else the merge base (the full gate without that line), reusing no
  pass, and names `LOOP_RERUN` in its command and `Env:` line, so its record is keyed apart from the worker's and a
  branch of that name already on origin makes it fail rather than reuse it.
- **Result:** the merge passes when one such record either was pushed by the CI's app (the forge's newest push to
  its branch set it to that commit, from the app account `loop.rerun_pusher` names, by default
  `github-actions[bot]`, the workflow token), or is named by its commit on a `Rerun: <commit>` line of a verifier
  pass on the head, or on a head of the same tree that carries its verdict (a fresh session the verifier started,
  in a repo with no CI, pushed it; `loop.py brief` tells the verifier so there, and `report` warns on a high-risk
  report there that names none). Otherwise `check merge` and `land` refuse, naming what is missing. A level with
  `rerun: false` keeps the worker's record as the proof, and so does a PR that owes no verifier pass: an exact
  revert, a bot's PR and an incubating PR that waives the verifier.

In a repo with CI the rerun is two jobs, so the PR's code never runs with a token that can write. The first, with a
read-only token, runs `check rerun <pr>` (`rerun: needed`, `done` or `not needed (<why>)`, by the rule `check merge` applies, the
one step on a head that needs none),
then, where needed, `local-ci --record --rerun --no-push`, which makes the record commit, keeps it as a local branch
and names it, and hands it on as a git bundle. The second, holding the write token, needs the first's success,
checks out and runs nothing of the PR, checks that the bundle holds one branch, `loop-gate/<the head's tree>-<key>`,
whose commit holds the head's tree with the head as its one parent, and pushes it; on a fork's PR, which gets no
write token, it says so in one line and pushes nothing. Its triggers include the PR's labels and reviews, since a
`risk:high` label or a verifier's `Risk: high` can raise the rating after the push.

What it does not stop: in a repo with CI, the PR's own code decides the first job's result and the record it hands
on, so a PR whose code fakes a green run still gets its record pushed; what the split stops is that code pushing
anything else, or a record of another tree, with the write token. A workflow file a same-repo PR edits runs in place
of the base's, so such a PR can change both jobs; the verifier reads that diff, and a project whose CI pushes records
keeps its workflows under `risk.paths`. Only one account's push counts, `loop.rerun_pusher`'s: a repo whose
workers push with that same token (an agent run inside the CI, whose token is the workflow's) gets no independence
from this route, since a worker's hand-pushed record is then that account's push too; name another app there, or
leave such a repo on the verifier's `Rerun:` line. With no CI, a verifier pass is a review by the shared
account, so the gatekeeper trusts the verifier's `Rerun:` line as it trusts its `SATISFIED:` line. Signed attestations
are #2143's Not now.
