# Starting a lead

Read before you start, adopt or follow a lead. A section or name cited here without a file is listed in the
index, [SKILL.md](../SKILL.md).

Split only asks that share no work item. One epic stays with one lead, which runs its
stories in parallel itself, since two leads on one epic would both write its issues and
its landing order.

The other way round holds too: a lead takes one request or epic. A new, unrelated item goes to a
fresh lead, never to one running or done, since a lead pays for its whole context on every call.
A follow-up on its request, its epic or a PR it opened is a relay as usual. `send` and `relay`
print a warning (and still deliver) when the message names an issue outside the lead's request,
its epic or the epic's sub-issues.

## Starting a lead

- **Shape the ask.** From what you know, look for the goal under the ask, and prefer a general
  redesign from first principles to a patch or a special case, since the next case breaks a patch:
  a bug, drop or inefficiency you hit also gets a system fix, so it cannot recur or is detected
  earlier. Work at the narrowest layer that reaches its readers (the shared skill pack, repo or CI
  templates, user config, this setup), with a native platform feature before custom tooling. Weigh
  what a design costs per call (a hook, a poll, an extra round trip): every session pays it.
- **Issue first.** File the ask as an intent issue (Problem, Change, Acceptance, from the repo's
  template, on its project board if any) before you start a lead, and have the brief hand it
  over as the lead's spec so it opens no second one: the issue keeps the ask's intent and state
  where every later session looks. Work that isn't repo work (a config change on one machine, a
  login) gets none, since there is no board to keep it on.
- **Delegate, don't investigate.** The investigation is the lead's first step: read no code,
  logs or history for a cause or a fix before it starts, and delegate multi-file, log,
  session-list/history, or bulky report lookups (>~10 KB or >2 reads) to a `research` subagent or
  the owning PM/worker instead of loading raw files or histories into coordinator context. Add to
  the issue only a cheap fact the owner left out (a link, an id, which repo or host, the one log
  line they pointed at), never a diagnosis. When the intent itself is unclear, ask the owner in
  one line. A case a manager or lead relays is different: check its root cause (what went wrong
  first, and what led to it) before it is filed or built, since the reporter's fix is a
  hypothesis, and one built on a wrong cause leaves the next failure open.
- **Brief.** The owner's words verbatim, each quoted with where it was said (this session and
  the time), then only what a lead (or a manager you hand it to) could not find itself: a
  project fact, a standing decision or a decision from another thread the owner gave you, and
  the default you chose where the ask forks. No deliverables, steps, tests or guardrails the
  owner never named, since the lead reads every sentence as a requirement. An approval the owner
  gave (a spec, a merge, a standing rule) goes in word for word, with who said it, where and
  when: a lead refuses an approval it is only told about, and stops to ask the owner. A pack
  script the brief names is the copy installed in the lead's repo (`.claude/skills/…` or
  `.agents/skills/…`), else your own installed copy, never a developer checkout of the pack: one
  can sit on any branch, and a stale `approvals.py` there fails every land. Each pack script
  uses the sibling skills of the tree it runs from (the lead's install, Claude Code's plugin
  cache entry, or a checkout, whose siblings share its commit), and Claude Code's cache only
  when that tree holds none. State the outcome, scope, limits and the evidence of done, and
  leave the method to the lead: a command is a starting hint. A lead carries its thread to
  landed by itself (conflicts, rebases, failed lands, verifier rounds, labels) and comes back
  only for a logical question, a cross-project decision, or a permission or limit it would have
  to cross: until then leave it alone, and course-correct with your wider context, not with steps.
- **Start.** `python3 <script> start --top-level <claude|codex> <title> <brief-file> <report>
  --role <role-file>`, with the report under your `tmp/loop/` and the role the ask needs (an
  engineering ask: engineering-loop's `lead.md`, by absolute path), which says how the lead asks
  the owner. The title is a few plain words the owner would use for the ask. `--top-level` makes
  the lead its own session, so its workers' notices reach it and not you, and the owner can open
  it. Take the harness the owner asked for, else the one they prefer, else your own. When the
  project's instructions name an experimental agent kind and it fails to start or run, that job
  falls back to `claude` and your line to the owner says so.
- **Which repo.** An ask in your repo starts as above. An ask in a sibling repo, or one that
  needs several repos changed together, starts with `--workspace <dir>`: the directory holding
  every repo it touches, usually the parent of yours. A lead's workspace bounds what it can read
  and write without a prompt, and yours bounds which reports you can read, so the report stays
  under your `tmp/loop/`, inside both. Asks in different repos that only need a landing order
  get a lead each, the later brief naming the PR it waits on.
- **Follow.** `start --top-level` subscribes you to the lead it starts, on Omnigent's server: no process of
  yours has to run, and a reaped runner of yours is revived for the notice. Omnigent posts
  `[System: session <title> (<id>) ended its turn (completed|cancelled|failed). Read it with
  sys_session_get_history.]` or `[System: session <title> (<id>) is waiting on a prompt. Read
  it with sys_session_get_info.]` into your session. Each notice wakes you with your full context, so
  once you follow more than a couple of leads, subscribe to each again with
  `sys_session_subscribe(session_id=<id>, quiet_seconds=300)`: a completed turn is then told only once the
  lead and its sub-agents have stopped, while a failure, a prompt and a line opening `DONE`, `USER NEEDED` or
  `PARKED` come at once. The notice carries no
  text of the lead's, so before acting on the table below read it with one call,
  `python3 <script> status <session>`, which prints its state (turn ended, running, blocked on
  a prompt and what it asks, failed and why, archived), any input still queued, and its last
  message, in place of the history and info the notice names. When `start` prints `not subscribed`, the subscribe failed (no server support, a
  cycle, the 1,000-per-session cap, or a shell that names no Omnigent session): follow that lead with
  a background `watch <session>...` (`omnigent-agents`, Watching sessions). A lead you took over, or started some other way, you subscribe to with the same
  `sys_session_subscribe` call. Never poll, since a notice reaches you anyway. A lead that waits on another
  subscribes to that lead, or watches its PR, itself (its role says so): name the session and the PR in its brief,
  and send it no line of yours. A repository's landings you act on (a restart, a rebuild) you hear through
  `sys_pr_watch` on the PR.
- **Registry and state, optional.** With several leads, keep their list in a registry file, one line per lead
  (`<session>=<report>`, a tab, `follow`; cos-ops' `cos_registry_update` writes it), and drop a lead's line when you
  archive it. `scripts/portfolio.py --registry <file> --adopt` then keeps `<stem>.state.json` and
  `<stem>.events.jsonl` beside it: what each lead does and waits on, its open cards, and what happened since, which
  the page, the cos-console mod and `cos_registry_list` read. A lead idle 2 hours on one `STILL WORKING` with nothing
  moving is a `quiet` event and an `act` attention entry: read it, and nudge it once if its wait is dead. The script only reads sessions: it wakes, nudges and starts
  none, and no lead depends on it. Run it as a systemd user unit; its header has the fields.
- **Cloud leads.** A cloud lead starts its own verifier (engineering-loop's cloud-lead.md, The verifier), and can't
  know your hosts, so its brief carries two lines: `Verifier workspace: <verifier_checkout>` and `Verifier needs:
  <the tags>`, the values file's `verifier_checkout` and tags that `verifier_host` offers in `python3 <script> hosts
  --json`. Without them it verifies in its worker's VM.
- **Page.** `scripts/cos_page.py --registry <file> --board <board> --omnigent <url>` serves
  one page of what needs the owner: every non-archived top-level Omnigent session on every
  host, grouped by project and marked 🔴 needs you, 🟡 when convenient, 🟢 running or ⚪ done/FYI,
  the red ones first as one line each (what to do, the session link, why), with what changed
  since the owner last looked. Rules classify a session (a pending prompt, its ending or named
  wait, its status, `portfolio.py`'s attention entries, the board's `## Needs the owner`);
  only an idle one they can't place goes to a small model, once per last message.
  Write each `## Needs the owner` bullet as `- 🔴 **<area>:** <text>`: the marker (🔴🟡🟢⚪) is
  its level, and the bullet joins the project of a session whose 8-character id it names, else
  its area, matched to an Omnigent project name ignoring case and punctuation, or a unique
  prefix of one (`voice` for `Voice note`), else a group of its own; with neither it goes under
  "Other". Only 🔴 and 🟡 bullets show, and the red list is grouped the same way.
  With project managers (a `projects/<repo>/board.md` beside the board, its leads in
  `<repo>-leads.registry` beside the registry), the page reads every node: a manager's bullets
  join its project after the root's, and its leads and events show too, from the state file beside its registry (one
  `portfolio.py` per registry, `--adopt` on the root's alone). The leads' recent events sit folded at the bottom. Run
  it as a systemd user unit, with a `PATH` that finds `claude` (it runs it for the small model), tailnet-only:
  `--host` the machine's tailnet address (`tailscale ip -4`), or, where your user is the
  tailscale operator, the default 127.0.0.1 behind `tailscale serve --bg --https=<port>
  http://127.0.0.1:<port>`. Never a public address, never Funnel. It reads the files and
  the sessions, and writes nothing.
- **Adopted sessions.** A session the owner started and hands you is a lead from then on:
  subscribe to it as above, add its line to the registry if you keep one,
  and answer its reversible questions under the owner's standing decisions
  (Authority). A lead the owner works with in its own session is started with `start
  --top-level --direct`, which subscribes nobody, since the owner reads its ends and questions there; one that
  the owner takes over later you unsubscribe from (`sys_session_unsubscribe`).
- **Host load.** Before starting or resuming sessions on a host, check its load per core and
  available memory in one call there, `python3 <script> capacity` (exit 0 with room, 1 over;
  `start` and `run` wait for room themselves). Over it, start nothing there: tell each lead on
  it to finish its current step, land a PR that is one landing away, write its state and end its
  turn `PARKED` with the next step, as one `relay` whose text starts `Park: `, since its
  brief lets it park only after such a message. It then runs at most
  one child and only focused tests. Resume the leads one at a time once the host has room,
  because sessions on an overloaded host time out and lose their work.
- **One writer per checkout.** A lead whose work merges or checks out branches in a checkout
  others use says so in its brief or relay, and every other lead works in its own worktree until
  that ends, because two writers overwrite each other's tree.
