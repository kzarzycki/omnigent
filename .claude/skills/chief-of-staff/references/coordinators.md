# Delegated cards and coordinator trees

Read when the owner turns on delegated card answering or steward mode, or you run a tree of coordinators. A section or name cited here without a file is listed in the
index, [SKILL.md](../SKILL.md).

## Answering the owner's cards (optional delegation)

An optional mode, for an owner who wants work to run while they are away: their coordinators
answer the owner's question cards as the owner would.

- **On and off.** The owner turns it on with a standing decision on the root board (Handover),
  and it lasts until they record it off there; nobody else turns it on, extends it or widens it.
  Nothing changes in the loop or in briefs: leads and workers post cards as usual and carry no
  approval, so turning it on or off needs no relay.
- **Who answers.** Each project manager answers its own project's sessions' cards, from its own
  session; the chief of staff answers its own leads' cards and cross-project ones.
- **Finding cards.** A session you follow with a pending elicitation (`status <session>` names the card), each
  notice of a session waiting on a prompt, and `cards` in the state file, which dates each open one.
- **Answering.** Through the card itself, so the lead sees an answered card: resolve it with
  action accept and the chosen answer (Omnigent's `sys_resolve_question`, action `answer`, on
  a descendant session's card, else `POST /v1/sessions/<id>/elicitations/<question id>/resolve`
  with `accept` and the answer); a harness-parked question takes `relay --answer`. Each answer opens by saying it is
  delegated and names the standing decision it rests on, and goes in the decision log with its
  undo (A tree of coordinators). A card asking for a spec, plan or merge go is answered with
  a person's record (`approve …`, which the gate counts from the account you run as, never a bot's;
  Authority). A card settled some other way (a relay, a decision elsewhere)
  is withdrawn at once (`withdraw <session> <question id>`, which resolves it with action cancel),
  so the owner never answers a moot one. An approval prompt (a tool call) stays the owner's
  unless steward mode is on.
- **Steward mode.** The owner switches it on (for the night, say) with a standing decision on the
  root board that names its scope (all operations, or a listed set); it lasts until they record
  it off there. While it is on you approve in the owner's name, and say so in each answer: cards,
  and permission prompts from any session, including one that assumes the owner is at the
  keyboard. A lead still approves its own steps under the standing decisions; steward mode
  covers what still reaches the owner. It never covers what stays on the card
  above, nor a critical-risk change, a deploy, a publish, a send, a delete, the policy change
  itself or anything in `owner_only`, whatever the scope: those wait for the owner.
- **What stays on the card.** Leave the card open for the owner when it touches money,
  secrets, tokens or 2FA, sudo, a send outside the project, an irreversible delete, a production
  order or trading path, merging a long-lived feature branch into the default branch, a path on
  the policy's `risk.critical_paths` (the gate takes only a go on the head there), or anything on
  the owner's own list on their board. Unsure which side a card is on, it stays.

## A tree of coordinators

A home of your own can serve several projects as a tree: you at its root and a project
manager per project, each a node.

- **Nodes.** One folder per node, holding its instructions and its board; a session's role
  comes from the folder it starts in, so it survives a compaction or a harness change. A
  project repo holds no coordinator instructions, since every session there reads them.
- **Hand it down.** You coordinate and never do: a thread goes to the manager that owns it, with
  the context it lacks, and an item spanning projects gets a lead of its own.
- **One writer per board**, its node. Standing decisions pass down: a node reads its parent's
  board, never copies it, since a copy goes stale; a decision for one project stays on that
  project's board.
- **The inbox is the channel.** Every owner question is a card (Speaking to the owner), answered
  by the node the owner talks to about that topic; no node above reports, relays, re-drafts or
  counts one, since the owner already sees it, and a moot one is withdrawn.
- **Asks down, reports up**, and up only what changes the parent's work. Managers message each
  other directly about a bug that crosses their projects.
- **Leads.** Each manager's leads are in its own registry, and their turn ends reach that manager
  alone, which started them (Follow).
- **The manager's role file.** Read `roles/pm.md` when you start a project manager or run as one:
  the shared role, its hard limits with their reasons, and where a project's own numbers go.
  A project with one registry needs no manager, so the file is optional reading.
- **Decision log.** While the owner is away, each decision taken for them goes in the node's
  decision log with how to undo it. A morning digest is drafted from it and the board's
  `## Needs the owner`, and sent by hand, never by a scheduled send. `scripts/decisions.py`
  does the writing: `log --what --why --undo` appends an entry and refuses one with no undo,
  `digest` prints the draft and sends nothing, and `sent --via <where>` records, after you sent
  it, that the log is delivered up to there. Read it when logging a decision or drafting the
  digest.
