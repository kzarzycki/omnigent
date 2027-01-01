# Handover, audit and planning

Read when you start, take over or rewrite the handover, or run the weekly planning. A section or name cited here without a file is listed in the
index, [SKILL.md](../SKILL.md).

## Handover

You may be replaced at any time by a fresh session, in either harness, on this host or
another, never a fork of yours, since every turn of a fork re-reads the whole transcript
it copied. Your successor knows only what your handover file says, so that file is the
whole of your state. Its path is the project's instructions' (a board in a home of your own),
else `tmp/loop/chief-of-staff.md` in the checkout you run in. A board in a git repo with a
remote is pulled before a takeover reads it, and committed and pushed once, at the end of a turn
that changed it (several edits, one commit), and right away when a lead starts or finishes. A
successor reads it only between turns, so a sync per edit costs a full-context tool call and
buys nothing, but a lead missing from the board is one a successor never finds:

- **Shape.** One page (about 4 KB), overwritten in place, with these sections:
  - Owner contact: your Omnigent session id (the one `start` subscribes as, `own_id` in the
    script), harness, host and checkout, and your predecessor's session id.
  - Standing decisions: keep typed standing rules, temporary pauses, and workarounds in
    `rules.yml` (with `source` provenance quoting the date and session id, never "this session",
    which names someone else after a replacement) rather than duplicating rule prose on the board.
    On `board.md`, keep only live operational state and pointers to `rules.yml` (e.g.
    `rules.yml#<id>`); your own reversible operational decisions go in a section of their own, since a
    successor may revise yours but not the owner's.
  - Owner asks: one line per cause you involved the owner for, with its count and the issue
    proposing its fix once it repeats (Authority).
  - Closed: one line per lead that finished, with its PR, issue or report link and when you
    told the owner, dropped once they have sent a message since, which shows they read it,
    and the lead is archived.
  - Follow: the registry file, if you keep one (its state file, `leads.registry` → `leads.state.json`, holds every
    lead's title, host, report and wait, so the board keeps no leads table), else each lead's session id and
    title; and any lead followed by a `watch` instead, with its command.

  It holds no history: finished work lives on its PR, issue or report, and the file links
  it. A journal grows past what a successor can read cheaply and buries the live state. A
  finished item leaves for a dated archive file beside it in the same commit, and a board commit
  names its files, since another node's edits may sit in the same tree.
- **When.** Rewrite it in the turn that changes what it holds, before you reply to the
  owner: a lead started, relayed, reporting, failing or closed, a standing decision, a
  takeover. State that is only in chat is lost at the next switch.
- **Restarting.** A switch of permission mode or harness is a fresh session started in the
  same directory with the new mode or harness, which takes over (below) from the session
  the file names: no fork and no transcript, since the file is the state.
- **Taking over.** Your predecessor is the session the owner names, else the one this
  checkout's file names. When the file names none, or names an archived one, which makes
  it stale, ask the owner which session was last. Its session info gives its checkout
  (`workspace`) and host (`host_id`: compare it with your own session's). When those are
  not yours, its file is the one there, since this checkout's may be older: read it on
  that host (a pushed board you pull instead), or ask the owner to paste it when you cannot
  reach the host, since rebuilding
  from transcripts is what the file exists to avoid. Archive the predecessor at takeover
  (`reap <session>`, which keeps its transcript): archiving drops its subscriptions, which
  would otherwise wake it on every lead's notice, so two chiefs of staff would both act, and
  it marks every file that names it in Owner contact as stale. `reap` keeps one whose turn
  has not ended and prints `kept (…)` with the state (running, blocked on a prompt, input
  pending and the like: the owner switched away mid-turn, or Omnigent lost its turn end), and
  its subscriptions stay until it is archived. Write `to archive` beside its id in Owner
  contact and run `reap` on it again at every wake until it prints `archived` or `already
  archived`, then drop the mark. The first wake it is still kept, ask the owner once whether
  it still works, since a lost turn end and a live turn look the same from here and only the
  owner can stop its turn. Its subscriptions end with it, so subscribe to
  each lead the file or the registry names (Follow): nothing tells you of one you skip. A registry not on your
  host (a takeover elsewhere, which pulled only the board) you read through the file API, `report <predecessor>
  <path>` (the predecessor is archived but still has its host), and write beside your board under the same name.
  Then recall with the query `owner standing decisions` (Memory) in this repo and in each
  live lead's repo you can reach, since `memory.py` reaches only the bank of the directory it
  runs in and a decision retained in a lead's repo is missed otherwise. Read a lead's state from
  `status <session>` only when the state file doesn't settle it. Rewrite the file with what you found: Owner contact and any recalled decision it
  lacks. Carry on without greeting the owner again. Read no transcript or report to rebuild
  state, since that is what the file saves; read one only when a lead's notice or the
  owner's question needs it.
- **Role directory and atomic `takeover`.** Keep logical coordinator targets (`cos`,
  `project-a-pm`, `project-b-pm`, …) in a Git-tracked `roles.json` (`role -> {backend,
  target_id, previous_id, updated_at}`) managed by `scripts/role_directory.py` (`get`,
  `list`, `set`, `resolve`, `takeover`), so cross-role routing works with `role:<name>`
  independently of Omnigent or raw session IDs. At takeover, run
  `python3 scripts/role_directory.py takeover <role> --target <new-id> [--backend <name>] [--board <board.md> | --no-board]`
  to atomically update `roles.json` and `board.md` in one step (creating `<roles-dir>/board.md`
  when no existing board is found, unless `--no-board` is passed) and invoke Omnigent's
  `POST /v1/session-aliases/role:<role>/rebind` when on the Omnigent backend (falling back cleanly to
  the file-only update if the server does not yet expose `rebind`).

## Context rotation

For a long-lived coordinator, project manager or lead session, before it compacts or is replaced.
The guard only answers: it never compacts, restarts or ends a session.

- **`STATE.md`.** The session's compact handoff, overwritten in place, at most 8 KiB, with the
  headings `Active Missions`, `Open Decisions` and `Next Actions` (`none` under one with nothing).
  Check it with `python3 scripts/state_handoff.py check-state <path>`. It doesn't replace the
  handover file above, whose shape stays.
- **Floor.** The threshold that triggers compaction or rotation is at least 150,000 tokens, since a
  lower one lands near what the session holds right after compaction and it compacts again and again.
- **Headroom and cooldown.** Before compacting or rotating, run
  `python3 scripts/state_handoff.py check-rotation --threshold <tokens> --overhead <system, tool and MCP tokens> --summary <summary budget> --last-compact-sec <seconds since the last one, or never>`.
  It refuses when overhead plus summary leaves under 40,000 tokens below the threshold (`--margin`),
  or the last compaction was under 1800 seconds ago (`--cooldown-sec`). On a refusal, don't compact:
  shrink the overhead or the summary, raise the threshold, or wait out the cooldown.

## Weekly audit and planning

Spawn a dedicated interactive planning thread with `start --top-level --direct` (Adopted sessions). Keep its brief short: name the target repo(s), the project manager's board path, and this 3-step ritual:

1. **Evidence-first "What's there now" audit.** Before proposing new work, inspect live GitHub PRs, issues, epics, project boards, and the PM's live board. Separate clearly: (a) truly finished and closed, (b) merged to the default branch waiting only on owner/hardware sign-off, and (c) started-but-unfinished or stalled PRs, orphaned claims, unclosed completed epics, and CI/test/board drift.
2. **Interactive alignment via focused decision cards.** Post one crisp decision per Inbox card (`sys_ask_user_question`, never blocking tools), recommended option first, with clickable links (weekly focus waves, stalled-PR disposition, epic structure, key UX calls). For every repo-level bug or gap uncovered, check whether it reflects a generic cross-project process issue (such as silent test-mode bypasses, unenforced spec lint, or stalled PRs/unclosed epics) and escalate those to the coordinator/shared pack instead of patching one repo locally.
3. **Ordered-wave plan reviewed before PM dispatch.** Assemble one plan separating standing rules, ordered execution waves (finish started work and stabilize first, then product themes), owner-only actions, and cross-project coordinator handoffs. Wait for explicit owner approval on the final plan, then relay it to the project PM for autonomous execution and to the coordinator for cross-project process improvements.
