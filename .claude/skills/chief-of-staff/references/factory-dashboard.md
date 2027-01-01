# Factory Dashboard

One page for what runs across the factory: **Needs You Now** (the open asks, with the Owner backlog and board reminders apart), **Active Initiatives** (started epics and standalone work, each with a state from real progress; parked and all other work folded below), and below-the-fold **Ops tabs** (work by repo, ready to build, recently completed 48 h, spend and circuit breaker, session tree and hosts). `factory.py` collects and serves it, so nothing but that process keeps it fresh: no agent, no LLM tokens.

    uv run scripts/factory.py --home <setup>           # serve on dashboard.bind:dashboard.port
    uv run scripts/factory.py --home <setup> --once    # collect once, print the JSON
    uv run scripts/factory.py --check                  # offline self-check of the stage & progress rules
    uv run scripts/initiatives.py --home <setup> list  # manage optional initiatives.yml manifest

## Values

The setup's `cos.yml` configures it, so every setup runs the same page:

| Key | What |
|---|---|
| `server` | the Omnigent server; else the session's own (`RUNNER_SERVER_URL`) |
| `board` | the root board whose "Needs the owner" bullets go to the Parked / Reminders drawer (manager boards in `managers[*].board` are read too) |
| `dashboard.repos` | `owner/name: short-name` of each repo on the page; required |
| `dashboard.aliases` | older repo names: a workspace folder name maps to a short name (`old: app`), an `owner/name` to an `owner/name` (`me/old: me/app`) |
| `dashboard.projects` | Omnigent project ids and the repo name of each |
| `managers` | a manager's session (its `session`, or one started in its board's folder) shows the first repo of its `scope`, ahead of `dashboard.projects` |
| `dashboard.redact` | words (regular expressions) shown as `[private]` in every title |
| `dashboard.prometheus` | Prometheus API URL for the spend tables; unset: no Prometheus calls and no such tables |
| `dashboard.initiatives` | optional structured initiatives manifest path (default `initiatives.yml`, beside home); missing file is ignored |
| `dashboard.epic_moving_days`, `dashboard.standalone_moving_days` | days a closed story or merged PR keeps an epic (default `14`) or standalone work (default `5`) `moving`; the standalone one is also how long an unused chat of the owner's stays in the main list |
| `dashboard.bind`, `dashboard.port` | where it serves, `127.0.0.1:8765` by default; a setup whose titles name private repos keeps 127.0.0.1 |
| `digest.forks` | optional list of `{repo, branch, upstream, upstream_branch, target_lag_days}` compared against upstream in `decisions.py digest --html` |

## Morning Digest (`/digest`)

`factory.py` serves `<reports_dir>/morning-digest.html` on `GET`/`HEAD /digest` and `<reports_dir>/<name>.html` on `GET`/`HEAD /digest/<name>.html` (404 when missing, `Cache-Control: no-store`, strict `^[A-Za-z0-9._-]+\.html$` validation with no path traversal or symlink escape). Served HTML is scrubbed with `dashboard.redact` (`[private]`) and token-shaped `SECRET` patterns (`[redacted]`). Generate a self-contained zero-CDN interactive report with `uv run scripts/decisions.py --home <setup> digest --html`.

## Needs You Now

The count is the open asks and nothing else: each is live work blocked on the owner, as the gatekeeper's `ask.py` defines it. A `needs-owner` label, a ready high-risk PR or a board bullet is not counted by itself.

- **Store** (`scripts/factory_asks.py`): the setup folder's loop config picks it, one per setup. With `backend: omnigent` the asks are the open question cards of live sessions; else they are each dashboard repo's ask comments (`ask.py list --repo`).
- **Rows** show the ask's kind (`decision`, `approval`, `owner step`), `urgent` ones first, then the longest waiting, with the time the ask was opened (a card the server gives no time: `time unknown`, listed last). An approval, or a wait on a PR to close, whose PR is merged is dropped at once.
- **Done checks**: the served page checks `approval` asks and asks with a `done_check` every 60 s, doubling to 5 min while nothing closes, and closes the ones that are over (a card is withdrawn, never answered). The issue stays open. `--once` closes nothing.
- **Permission prompts, not asks**: a tool approval that holds a session is listed apart, outside the count.
- **Owner backlog**, outside the count: open issues labelled `loop:hold`, and a held PR only when it closes no issue and every session on it is archived.
- **Parked / Board reminders**: `## Needs the owner` bullets from root `board.md` and `managers[*].board`, in a collapsed drawer. A bullet whose `#N` is closed or merged, or whose session is archived, is flagged `stale` and hidden behind a nested toggle.

## Active Initiatives

`scripts/factory_work.py` puts every open PR and every live session but a coordinator's (role `manager`, a `session` of `managers` or the `cos_session` in `cos.yml`, or a title that is only `CoS`, `Chief of Staff`, `PM` or `Project Manager`) in exactly one row of three lists:

- **Main list**: started epics (manifest entries, and `epic` issues with a story, an open PR or a live session), with their stories, PRs and sessions inside them only; and standalone work: an open issue in flight with no parent epic, a live lead with none, and the owner's own brainstorm and direct sessions (role `brainstorm` or `direct`, or one with no role that the owner opened or that is kept: `omnigent.keep`, legacy `omni.keep`). A PR that declares no issue shows in the epic or issue whose session works on it.
- **Parked**, folded: the same kinds of row whose epic or issue carries `loop:hold`, or whose manifest entry is paused.
- **Other work**, folded, with each group's count in its closed header: PRs without issue or epic; dependency updates (by bot author, `renovate/` or `dependabot/` branch, or `dependencies` label) and how many fail CI; **your idle chats**; idle workers and verifiers; alerts, scheduled and one-off runs (Omnigent's schedule label, or a title that opens with `alert:`, `job:`, `one-off:`, `scheduled:` or `triage:`) and any kind of session the page does not know.

**Your idle chats**: a standalone brainstorm or direct session of the owner's moves to Other work once neither it nor any live session under it was used for `dashboard.standalone_moving_days`, oldest use first, and returns when one is used again. A running session or an open question on or under it keeps it in the main list. Nothing is archived; leads and issues never move.

**What ties work to an issue**: a PR closes it (GitHub's own link), or a line of its body opens with `Closes`, `Fixes`, `Resolves` or `Part of` and the ref; a session claims it, or a PR on it (Stages lists the records that count). A plain `#N` ties nothing, nor does a coordinator that started two sessions. A session that claims no work shows with the nearest session above it that has a row; one that claims other work never does.

**Summary**: the manifest's, else an epic's next step, else the last status line of its newest session, left empty when that line is a prompt of a plugin, the harness or Omnigent (`[System: …]`).

An approved issue nobody works on is not listed in its epic's row: the row says how many are ready to build and links to them in the **Ready to build** tab. Every other open story stays in the row.

**State**, the first that holds. GitHub's `updatedAt` counts for none, since a comment moves it:

| State | When |
|---|---|
| needs you | an open ask on it (**Whose ask it is**, below) |
| parked | `loop:hold`, or paused in the manifest |
| all stories done | every story closed, no open PR; the row asks to check for remaining work, then close the epic or add a story |
| moving | a session runs now, a story closed or a PR merged within the window (`dashboard.*_moving_days`), or an open PR on it has a non-merge commit (parent count ≤ 1, timestamp `min(authoredDate, committedDate)`) in the last 24 h |
| waiting | it would be stalled, but every open PR on it is stacked on another open PR of the same repo (its base is that PR's head branch), or its issue has an open `blocked_by` issue on GitHub (every issue, for a manifest entry of several) |
| stalled | none of these |

A waiting row reads `Waiting for <repo>#<n>`, linked, and names each such PR or issue. What it waits for keeps its own state. A row with one open PR idle on its own stays stalled, and so does one in a cycle, one that waits only for work inside itself, and one whose blocker closed or merged. A fork's branch is never a base here.

Each row shows the date of its last real progress: running now, the last story closed, PR merged, or non-merge commit on an open PR, or none yet.

**Whose ask it is**, the first that holds:

1. The ask names an issue or PR (`blocked_ref`), whoever posted it: that item's row. An item in no row: the asking session's row, if it has one.
2. It names none and its session works in an epic, an issue or a manifest entry: that row.
3. The GitHub issue and PR URLs in its question are all in one row: that row. A merged PR is in the row of the issues it declares.
4. Otherwise the asking session's own row. A coordinator has none: its ask is on the one row that holds all its claims when the question links nothing, else on no row (it still shows in Needs You Now).

**Order**: needs you (urgent, then longest waiting), moving (running, then latest progress), all stories done, stalled, then waiting (both oldest progress first). The main list and each Other work group sort both ways by state, progress (share of stories done), recency (last real progress), age, repo and 7-day cost; rows with no value come last both ways. A group opens oldest progress first, idle chats by last use. The browser keeps each list's sort.

**Cap**: every open issue and open PR is read, 50 a page, up to 20 pages (1,000) of each; a note names each repo with more.

**Manifest (`initiatives.yml`, optional)**: managed atomically via `scripts/initiatives.py` (`upsert`, `pause`, `resume`, `prune`, `validate`). Each entry names `id`, `title`, optional `owner`, `summary`, `label`, `epics`, `issues`, `prs`, `sessions`, `paused`, and `progress_override`, and takes the work it lists before anything is discovered. `prune` removes entries whose listed work is all closed or merged.

**Estimated `%` rubric:** `Brainstorm (10%, 15% with an open ask) → Spec (25%) → Build (50%) → Verify (75%) → Merge (90%) → Done (100%)`. Multi-item and epic rows roll up across closed stories (100%) and open items. A session's `status.progress` label (0–100) or a manifest `progress_override` newer than 48 h and than the latest live transition overrides the rubric.

## Ready to build

The tab lists each approved issue (stage *Spec approved*) that has no open PR and no session on it, so an open `approved:spec` issue is here or in Active Initiatives, never in both; one on `loop:hold` that no epic holds is in the Owner backlog instead. A session is on an issue by the same rule as in Active Initiatives: a live lead, worker, verifier or direct session counts between its turns too.

- **Groups**: one per epic (or manifest entry), titled as its row in Active Initiatives and marked when that row is parked, then the standalone issues. Bugs (`kind:bug`) come first in each group.
- **Wait**: the time since `approved:spec` was last added (else the approval label the issue carries), never GitHub's `updatedAt`. It sorts both ways, longest first by default; bugs stay first and an issue with no known approval time last.
- **Below, not counted in the tab**: epics nobody has started and no approved spec covers, and manifest entries with no work. An epic on `loop:hold` is in the Owner backlog.

## Sources

| Source | What | How often |
|---|---|---|
| Omnigent API (`server`) | live sessions, the newest 1,000 sessions with archived ones (about 3 days), hosts, open question cards, scheduled tasks, `/v1/circuit-breaker/status`, `/v1/usage` | every 60 s |
| GitHub GraphQL (`gh`) | issues, PRs, checks, tags of `dashboard.repos`: every open issue and PR, plus every open epic, approved spec and `loop:hold` issue. About 15 points a repo each refresh, more for each extra page of 50, of GitHub's 5,000 an hour | every 5 min while the page was opened in the last 30 min, hourly otherwise; opening the page with GitHub data older than 5 min refreshes it at once |
| Prometheus (`dashboard.prometheus`) | Omnigent's `omnigent_usage_*`: cost and tokens by harness, model, host, project and role (24 h, 7 d) and cost per PR (7 d); burn rate per harness (15 min) and the breaker's own gauges; breaker events (24 h); `omnigent_rate_limit_used_percent` | every 60 s when set, skipped when unreachable |
| the board (`board`) | the board's "Needs the owner" bullets | every 60 s |

The Omnigent client is the installed `omnigent-agents` skill's `omnigent_agent.py`, so the collector needs an `omnigent login` on its host. `gh` needs a login too.

## Stages

Each item's stage comes from what GitHub shows, so nobody keeps a label up to date:

- **Idea**: an open issue without an approved spec.
- **Spec approved**: `approved:spec`, `spec:paths` or `approved:plan`, and no open PR yet. *Ready to build* lists the ones nobody works on.
- **Building**: a draft PR.
- **Verifying**: a PR out of draft, or a verifier session running on it.
- **Queued**: `queued`/`loop:queued`, `approved:merge`, an approving review, or Mergify's merge-queue check in progress.
- **Shipped**: merged. *Recently completed* lists the stories closed as completed and the PRs merged in the last 48 h, newest first.

An issue takes the stage of its most advanced open PR. An epic takes the stage of its least advanced open story. An epic someone has started shows whether anyone moves it instead: **Needs owner** when an open story carries `needs-owner`, **Active** when an open story is building, verifying or queued or has a running session, **Waiting** when stories shipped but nobody works on the rest (a sub-epic passes its status up). Its line names the next step: how many stories need a spec and how many have an approved one, or closing the epic once every story is done. A session belongs to every item it records: the refs in its `inherit.work_items` label (Omnigent copies `inherit.*` labels to the sessions a session starts), the PR Omnigent links to it, and its `omni.pr` label. A coordinator's own `inherit.work_items`, copied unchanged to a session below it, is no claim of that session. A lead, worker or verifier that records none falls back to a PR or issue number in its title. A lead's own GitHub records also count, because every lead writes them, cloud VMs included: an issue shows the session its `Session` field names, and a PR the session its last `Owner: <link>` comment names. Either way the item also gets every session started under that lead (by `parent_session_id` or the creator label), so its workers and verifiers show without any label; under a coordinator it gets the coordinator alone. Its role is its `omni.role` label, else a guess from its title; a lead found this way reads "lead".

## Claims and lineage

Each PR and issue in flight (building, verifying or queued) is **claimed** while a live session works on it, **orphaned** when only archived sessions did, and **unclaimed** when no session ever recorded it. An issue also counts the sessions on its open PRs. *Work by repo* marks the orphaned and unclaimed ones. Archived sessions show as struck-through chips that still link to the session.

## Sessions & Hosts

Running sessions, failed ones and **failing scheduled tasks** (active tasks whose last run failed, read by `scripts/factory_sessions.py`) are expanded. **Idle sessions**, **Offline hosts** and the session tree, which repeats every session, are folded, each with its count in the header; what you open or close stays that way in your browser. A session in any other state is listed expanded under *Other sessions*, so none is hidden. A paused task is not listed. The page archives nothing: Omnigent does that.

*Session tree* nests every live session under the one that started it (`parent_session_id`, else the creator label) and names the PRs and issues each records.

## Spend and limits

Omnigent's spend today, over 7 and 30 days; the circuit breaker's mode, thresholds, trips and snoozes; its warn and trip events in 24 h; the burn rate per harness; any rate-limit use; spend grouped by harness, model, host, project or role (a chip picks which); and the costliest PRs over 7 days. A PR's cost is the cost of the sessions Omnigent links to it; a session on several PRs splits its cost evenly.

Every row starts with its kind (Epic, Issue, PR, Draft) before its number, since GitHub numbers issues and PRs in one sequence. The header says how old the session and GitHub data are, and turns amber when either is stale. The page re-reads the data every 60 s.

Token-shaped strings and the `dashboard.redact` words are redacted from every title.

## Hosting

Run it as a service of the account that owns the setup, with `omnigent login` and `gh auth login` done for that account. It binds 127.0.0.1 by default; reach it from elsewhere through something that adds its own login (a tailnet-only proxy), never a public address.

The HTML morning digest and fork-health renderer live in `scripts/digest_html.py`.
