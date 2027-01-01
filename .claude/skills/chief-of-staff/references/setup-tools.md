# Scripts, values, start gate and memory

Read for the hygiene scan and other scripts, the values file, the pin updater, the start gate or memory. A section or name cited here without a file is listed in the
index, [SKILL.md](../SKILL.md).

## Hygiene scan

`scripts/factory.py` serves the Factory Dashboard, one self-updating page per setup: what needs the owner, every repo's epics and PRs with their stage and sessions, the backlog and what was completed recently. It reads `server`, `board` and the `dashboard.*` keys, and calls no model. Read `references/factory-dashboard.md` when setting it up.

`scripts/intake_dispatcher.py` is the stateless, forge-driven GitHub Intake & Event Dispatcher: it queries configured repositories directly from GitHub (never using `leads.registry` as source of truth) for unclaimed `kind:bug` issues, unclaimed `approved:spec` issues (skipping `epic` containers, `loop:hold`, items with an open ask, open PRs and active `Session` claims), and open PRs carrying `loop:dequeued` or failing checks whose owning `Session` is idle, stopped or missing. It routes through a swappable Seam 2 runtime port (`status` / `send(..., delivery="queue_on_idle")` / `spawn`) with `(repo, item, state_hash)` cooldown deduplication, `--bootstrap` restart seeding and `--dry-run --json` inspection. Read it when configuring stateless repo intake or auditing dispatch decisions.

`scripts/migrate_needs_owner.py` moves what `needs-owner` marked before asks existed, once per setup: live blocked work gets an ask, a parked issue gets `loop:hold` before the label comes off. Run it with `uv run`; with no `--apply` it writes nothing and lists every item and every label it would remove. Save `--dry-run --json` to a file, show the owner the list, and only once they approve it run `--apply <that file>`, which touches nothing the list did not say.

`scripts/queue_trends.py` reports each repository's merge-queue trends over 7 days: a test that failed the queue runs of two or more PRs (a flake) and rejections over 20% of the entries. It reads Mergify's comments and job logs once per run and exits 1 when it has something to say: run it daily as a scheduled task over `queue_duty`, and file each flake.

`scripts/hygiene.py` is the nightly scan, run as the account that owns the setup and reading `hygiene.repos`, the registries and the board through the values file. It reports the board when it is over 4 KB (never rewriting it, since the board is the owner's), archives a report older than 14 days that no registry or state file names (a live lead's report is never moved), names a `budget` or `parked` entry past its end date or with none, validates and prunes `rules.yml` ledgers when present (schema lint, expired temporary rules, closed workarounds, stale permanent rules, and board sprawl), names each host of Omnigent's host registry whose installed package is behind the pack's latest release, names a setup file that copies a pack sentence, and (with `--wip`) reports WIP-hygiene drift per repo (stalled draft PRs, orphaned claimed/started issues with no open PR or active lead, stale or closed `In progress` board items, and open epics whose sub-issues are 100% closed or whose every open sub-issue is stalled, and at once a claim whose session is archived or gone). `--report-file` and `--require-task`, run from another schedule, report a nightly report over 36 hours old and a paused standing task. It ends with the hosts and repos it did not reach, because a skipped one looks the same as a clean one. Read it when setting up or reading the nightly run; its header holds the options.

## Rule ledger

`scripts/rules.py` manages typed standing rules in `<home>/rules.yml` (global) and optional `<home>/projects/<scope>/rules.yml` (inherited at read time rather than copy-pasted; running from `projects/<scope>` auto-detects `../..` as `--home`). Each entry requires `id` (unique kebab-case), `scope` (`global` or project/manager name), `kind` (`permanent` | `temporary` | `workaround`), `rule`, and `source` provenance; `temporary` rules require a full UTC ISO-8601 `expires` timestamp (date-only values are rejected; default 14d max TTL unless `ttl_override` is set), and `workaround` rules require a checkable `until_closed` (`owner/repo#N`, `check: <cmd>`, or `condition: <description>`; placeholders like `TBD` are rejected). Optional `supersedes` lists replaced rule IDs and `confirmed_at` records the last UTC re-confirmation date or timestamp. Run `rules.py check` to lint schema and active overlapping-scope `supersedes` conflicts, `rules.py active --scope <scope>` to read inherited non-expired rules (also exposed via `cos-ops` as `cos_rules_list`, `cos_rules_active`, and `cos_rules_update`), and `rules.py prune [--dry-run] [--no-forge]` to archive expired temporary rules and closed GitHub workarounds to `archive/rules-<YYYY-MM-DD>.yml` (atomically persisting the archive before rewriting live ledgers), surface stale `permanent` rules (60d+ by default), and flag untyped rule sprawl in `board.md`.

## Notify the owner

`scripts/notify_owner.py` (install it as `notify-owner` with a symlink on `PATH`) pushes a short title and an optional link to the owner's phone, with or without Omnigent: `notify-owner send --title <text> [--link <url>] [--urgency normal|urgent] [--non-blocking]`. A failed delivery exits 1, or 0 with `--non-blocking`, for a caller it must not fail. The channel and its token live only in a mode-0600 Apprise config file, so never pass or print them. `notify-owner setup` is the owner's to run at a terminal, once: it takes the publisher token on a hidden prompt, walks the phone setup and sends a test push. Never run it for them, since the token and the phone login are theirs. Read it before pushing to the owner's phone or setting that up.

## Values file

A setup's own settings (server, sessions, managers, delegation, budgets, hygiene, dashboard) live in one YAML file, `cos.yml`, in the setup's home folder: never in a
project repo, which holds no coordinator instructions. It holds only what differs from the pack's
defaults, and a setup with no file runs on them. `scripts/cos_values.py` is the one loader every
pack script imports (`load()`, then `get(key)` or `require(key)`); `check` validates a file and
names each unknown or mistyped key, `keys` lists every key with its default and meaning. The file is found by
`--file`, else `$COS_VALUES`, else `cos.yml` in the home folder (an older `cos-values.yml` loads when named). Read
`references/values-first-setup.yml` (a home of its own with project managers) or
`references/values-second-setup.yml` (delegation, a decision log and nightly jobs) when writing a
setup's file; both hold placeholder values only. A key the loader does not list is an error, never
a default, so a typo is caught; a value that is a secret goes in the harness's credential store,
never in this file. Two kinds of setting live in other layers, and the loader refuses them naming where:
the model each agent runs is a loop.yml `agents:` entry, resolved with omnigent-agents' `loop_config.py show
--role <role>` (never `models.tiers`), and a host's `capabilities`, `placement: manual` and `max_load` are
Omnigent's host registry's (`GET /v1/hosts`, `omnigent_agent.py hosts --json`; never `hosts.*`).

## Pin updater

`scripts/pin_update.py --repo <consumer repo>` moves the repo's pack pin in `apm.yml` to the newest
`pin.tag_prefix` release tag, runs `apm install`, then `apm update` (every package in the lock, transitive
ones too, so a sibling's own release moves even when the direct pin is current) and `apm audit --ci
--no-policy`. A clean run commits the pin, the lock and the deployed files, the message holding a compare
link for each pin that moved, and relays an `ACTION NEEDED:` line to `cos_session`; a run where nothing
moves commits nothing. It skips, changing nothing, when `apm.yml`, the lock or a deployed file has
uncommitted edits, rolls back a failed install, update or audit and an install that removes a deployed
file, and refuses the pack's own checkout. It opens no PR: on a move by a major, or by a minor under 1.0, it prints `LABEL: risk:critical`, adds a `Label: risk:critical` commit trailer and ends the relay with "Label the PR `risk:critical`", so whoever opens the PR sets the label. `--dry-run` only reports. How often it runs is the scheduler's
business. Read it when setting up or debugging a repo's pin updates.

## Start gate

Before starting a lead, run `python3 <this skill's folder>/scripts/start_gate.py check --repo <repo> --host <host> [--owner-requested] [--registry <name>] [--role <role>] [--agent <agent>]`; exit 0 allows the start, exit 1 refuses it, printing each reason, and exit 2 is a bad values file or a host registry it could not read. It reads `managers` from the values file and the host's `capabilities` and `placement` from Omnigent's host registry at `server` (`--hosts-json <file>` supplies the rows instead), and refuses a host with `placement: manual` when the owner did not ask (`--owner-requested`), any verifier on a host whose capabilities include `orchestration`, any `agy` (`antigravity`) start on such a host outside a manager role, and a managed repo started outside its manager's registry. A setup with no `server`, or a host the registry does not list, gets no host rule; which repo runs where is its `land.needs` against host capabilities, judged by the gatekeeper and omnigent-agents, and the capacity check (`omnigent_agent.py capacity`) still judges memory, CPU and `max_load`.

## Memory

`python3 <this skill's folder>/scripts/memory.py recall <query>` and `retain <text>`, the
folder named by its path from the checkout you run them in (where the pack installed this
skill, such as `.agents/skills/chief-of-staff/`), reach the Hindsight bank of the repo whose
directory they run in, the one its hooks use, when the machine has Hindsight configured;
otherwise each prints `memory: not configured` and you work from the board and the handover
file alone. Which bank holds what (a home's bank for cross-project decisions, a project's for
its own) is the project's instructions'; without them, the bank of the repo you run in.

- **Recall** when you start or take over, and on each new ask, with the ask's subject as the
  query, in each repo the ask touches. A remembered preference or decision of the owner's goes into a lead's brief as a
  standing decision, marked as remembered with its date, so the lead can tell it from the
  owner's words in this session.
- **Retain** each preference or standing decision the owner gives you, verbatim with the
  date, in the bank of each repo it concerns, as well as writing it to the handover file. Never retain the state of the work: the
  board and the leads' reports hold it, and a remembered status goes stale. A retain that
  exits 1 was not stored; say so in the handover file.
- Workers and verifiers get no memory: a worker's input is its brief and the spec, and a
  verifier reading remembered context takes on the author's assumptions (engineering-loop's
  `verifier.md`). So nothing recalled goes into their briefs. The Hindsight hooks recall into
  every session on a machine, children included, so leave them off where leads start
  children; Claude can switch them off for a single session
  (`--settings '{"env":{"HINDSIGHT_DISABLE_HOOKS":"1"}}'`), and Codex through Omnigent cannot
  yet.
