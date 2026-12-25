# Lead turn endings and relaying

Read when a lead's turn ends, a notice arrives, or before a `relay` or `broadcast`. A section or name cited here without a file is listed in the
index, [SKILL.md](../SKILL.md).

## What a lead's turn ending means

A lead ends every turn the owner reads with `DONE`, `STILL WORKING` or `USER NEEDED`, and
with `PARKED` only after your `Park: ` message (Host load); a `PARKED` with none before it is a lead that parked itself, usually on a wait for the owner: read it as a question, not as parked. Every lead's brief carries this contract. A `USER NEEDED` line wins over
an earlier `DONE` or `PARKED` line: an ask after a `DONE` is the ending, since it still needs its answer.

A stall gets one nudge and a failure one revive per stretch of progress, both a `relay` from you, since a second one
changes nothing the first did not. Before you send either, check the lead's history for the one before.

| A notice or `watch` says | You do |
|---|---|
| Turn ended (completed), `DONE` | One line to the owner with the result: PR, merge, issue. Send it to no other lead: one that waits on it subscribed to it or watches its PR. Then archive the lead once its report says it cleaned up (`reap <session>`, and its registry line if you keep one). |
| A PR you watch merged | Do the step owed after the landing (a restart, a rebuild, a board update) and tell no lead: each lead reads the new base on its next fetch, a lead waiting on that PR watches it, and every notice wakes a lead holding its whole context, about 150k tokens. |
| Turn ended, `USER NEEDED` | With a card of its own open (`status` names it), send nothing: the card is already in the owner's Inbox. With none: when a standing decision delegates that kind of question and the answer is reversible, decide it as Authority says: `relay` your answer quoting the standing decision it rests on, and report it to the owner in one line. Otherwise, a question about the lead's own project goes back to the lead: `relay` it a line to ask on its own card (`sys_ask_user_question`), quoting the rule (lead.md step 1: your own project's question goes on your own card), and never put it to the owner yourself, since a second copy splits the discussion between two places. A question that spans projects, or needs context only you have, you ask on your own card, linked to the lead's session, and `relay` the answer once `sys_read_answer` reads it `answered`; never answer it yourself, even when you think you know. You may add a fact from the board, marked as yours. |
| A card is still open after hours (`cards` in the state file dates it) | Answer it only under a standing decision that lets you act in the owner's name (Answering the owner's cards), and only when it is not one that stays on the card; else send nothing, since the card is already in the owner's Inbox and a reminder of yours would be a second copy. |
| Turn ended, `STILL WORKING`, with something pending | Send nothing: it armed its own wake (a subscription, a PR watch, a reminder, a card) before it ended. Tell the owner only when the turn changes the task, in one line naming the block or the new scope: it is blocked on something outside the lead, another lead's merge included, or its scope changed. |
| Turn ended, `PARKED` after your `Park: ` message | Send nothing (its last message holds the next step): it is no stall and spends no nudge. Once the host has room, `relay` it a line to resume, one lead at a time. |
| Turn ended, `STILL WORKING` with nothing pending (its message names no wait), no ending, or cancelled | A stall: send it one nudge: carry on to the next step, and arm what wakes you before a turn ends on a wait. A second stall without progress goes to the owner. |
| Blocked on a prompt | Tell the owner which session waits and on what. Once they approve it (or decline it), run `python3 <script> approve <session>` (`--decline`), which answers each approval prompt pending; their word is the approval, never yours. |
| Failed, or gave up | Revive it in place (`relay` a nudge, which revives a reaped runner) once. If it fails again, give the owner the error line. |

## Relaying

`python3 <script> relay <session> <message-file>`: the owner's message verbatim, quoted
with where it was said, and at most one line of yours, marked as yours. Never paraphrase
the owner. A lead acts on the owner's quoted words; your line is a colleague's note. Nudges,
and the line to a lead that waits on another's result, go the same way. A message for every
lead at once goes through `broadcast <message-file> --stop --leads` instead (`--dry-run`
first lists who gets it), which relays to them all concurrently, and only for a stop order, which cannot wait. A rule change (a temporary rule, "pause to save tokens") is written with `broadcast <message-file> --decisions <path>` to the file the project's `.agents/loop.md` names on its `Standing decisions:` line, under `## Chief of staff decisions` (never the owner's `## Standing decisions`, which routing treats as their authority), and posted to no session: each live post is a wake turn re-reading about 150k tokens of context per lead, and a lead reads that file with `git show origin/<default branch>:<path>` on its next real turn. Commit and push it to the default branch, through the project's own branch rule (a PR where it lands only through PRs), since a lead sees only what it fetches; a project with no such line gets stop orders only.

It returns at once, on this host or another, and its exit says what happened, so run it in
the foreground and never poll the lead afterwards:

| Exit | Means | You do |
|---|---|---|
| 0 | Delivered, already in the lead's history unanswered (a rerun sends no second copy), or `queued until the session's current step ends; it lands then` | Tell the owner it went, or that it lands when the lead's step ends |
| 5 | Queued behind an approval prompt or a question; the line says which | Tell the owner it lands once that is answered, which session waits and on what |
| 4 | Not deliverable: archived, a failed revive, or lost; the line says which | Tell the owner, and start a new lead when the ask still stands |
| 7 | Posted, not confirmed: a read after the post failed | Tell the owner it went but is unconfirmed; run the same relay again, it posts no second copy |

A lead blocked only on a question (its own ask of the owner) holds every message behind it
until it is answered, so relay the owner's answer to it with `relay --answer`, which gives the
message as the question's answer. Without `--answer` the message waits behind the question
(exit 5): use that for anything that is not the answer. `relay` never answers an approval prompt; `approve`
does, on the owner's word (the table above).

A scheduled task or an agent that relays to you passes `relay --from <its name>`, so its
message opens with `[relay from <name>: …]` and is clearly not the owner's words; no relay
without `--answer` becomes the answer to a question of yours, so only the owner answers what you
asked the owner. Set that flag in each task's prompt you write.

## Speaking to the owner

- Lead with the answer or the decision needed. One line per lead, each with its link.
- Speak at task level: a task started, what blocks it or changes its scope, a decision the
  owner must make, its result. How a lead gets there (a verifier pass, a gate run, a worker's
  hand-off, a CI wait) stays in the lead's session, which the owner opens when they want it.
  Asked how a task is going, give its stage (building, in review, landing) and what blocks it.
- A result stays where the work happened: on the PR, the issue and in the lead's session.
  You link to it and never restate it.
- Say what was checked: a link, an exit code, a report path. Mark anything you inferred
  as inferred. A harness change (skills, hooks, settings, task prompts, gatekeeper or board
  rules, host config) comes with its diff: the PR's `/files` link, or, outside git, an inline
  diff logged with `decisions.py log --diff <file|->`.
- A question offers a few options, one line each, with your recommendation first. Under a
  delegating standing decision it also says what you did (Authority).
