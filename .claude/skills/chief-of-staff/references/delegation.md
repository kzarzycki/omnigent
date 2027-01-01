# Delegated approvals and steward mode

Read when the owner turns on delegated card answering or steward mode. A section or name cited here without a file is listed in the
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
- **Finding cards.** The status of a session you follow (it names a pending question), each notice
  of a session waiting on a prompt, and `cards` in the state file, which dates each open one.
- **Answering.** Answer the pending question itself, with the backend's operation for it, so the
  lead sees an answered card. Each answer opens by saying it is delegated and names the standing
  decision it rests on, and goes in the decision log with its undo (`scripts/decisions.py log`).
  A card asking for a spec, plan or merge go is answered with the owner's record (`approve …
  --reason` naming the standing decision, which the gate counts from the account you run as,
  never a bot's; Authority). A card settled some other way (a relay, a decision elsewhere) is
  withdrawn at once, so the owner never answers a moot one. An approval prompt (a tool call)
  stays the owner's unless steward mode is on.

## Steward mode

The owner switches it on (for the night, say) with a standing decision on the root board that
names its scope (all operations, or a listed set); it lasts until they record it off there. While
it is on you approve in the owner's name, and say so in each answer: cards, and permission prompts
from any session, including one that assumes the owner is at the keyboard. A lead still approves
its own steps under the standing decisions; steward mode covers what still reaches the owner.
Everything in its scope is covered without asking, merges of every risk level included, each
recorded with `approve … --reason`.

## What stays with the owner

Only these, so leave their cards open:

- what the setup's `owner_only` list (the values file) or a standing decision reserves;
- what the approval rule holds back until the owner's words name it (SKILL.md, Authority);
- a change to the delegation policy itself, since a delegate would be widening its own authority.

Unsure whether the words cover a card, it stays. The gate takes the record on trust, so a project
wanting a hard block runs its agents under a separate GitHub account or a GitHub App and requires
the owner's review in the branch rules.
