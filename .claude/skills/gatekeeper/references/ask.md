# Asks

An ask means one thing: live work is blocked on the owner. A parked item with no work waiting on it is no ask: put
`loop:hold` on its issue instead.

```
uv run ask.py open --kind decision|approval|owner_step --ref <ref> [--question <text>] [--urgency urgent]
                   [--done-check <predicate>] [--id <id>]
uv run ask.py close <id> [--ref <ref>] [--note <the answer>]
uv run ask.py list [--ref <ref>]
uv run ask.py check [--ref <ref>]
```

`open`, `close` and `list` print JSON. `check` closes every ask that is over, prints `{"closed": [...], "open": [...]}`
and exits 3 while one is still open. A refusal exits 1.

## Schema

| Field | Value |
|---|---|
| `id` | unique on its item; generated unless `--id`. Opening an open id again replaces it; a closed id is never reused |
| `kind` | `decision`, `approval` or `owner_step` |
| `blocked_ref` | `owner/repo#12` (written `12` or `#12` too), or a local ticket file's path |
| `urgency` | `normal` (default) or `urgent` |
| `done_check` | optional, `approval` and `owner_step` only (below) |
| `question`, `opened`, `closed`, `note` | the text asked, the times (UTC), and how it ended |

## When an ask closes

- Any kind: `close`, when the owner answered or says it is done.
- `approval`: also `check`, once the PR it sits on is merged or closed.
- With a `done_check`: also `check`, once the predicate holds.

A `done_check` is one of these, each read-only; nothing else runs, since an ask is read from a comment or a file:

| Predicate | Holds when |
|---|---|
| `github_approval[:spec\|plan\|merge]` | the approval (spec by default) is recorded on the item; only a trusted comment counts, a later `Withdrawn:` voids it, and a plan's or merge's also has to be newer than the ask |
| `github_pr_closed` | the PR is merged or closed |
| `github_secret:<NAME>` | the repo has the Actions secret |
| `path_exists:<path>` | the repo-relative path exists in the checkout |

The `github_` ones are refused in the local store. Without a runner, `check` runs only when someone calls it (by hand
or from a scheduled job), and closing an ask wakes no session.

## Stores

One per setup, never two in sync:

| Setup | Store |
|---|---|
| an installed adapter says it holds this checkout's asks (below) | the adapter's |
| `tracker: local` (`.gatekeeper.yml`) | an `asks:` block, fenced as YAML, in the ticket file; no forge call |
| anything else | GitHub: one `<!-- ask:v1 [...] -->` comment on the issue or PR, and `needs-owner` while an ask on it is open |

In the GitHub store only `ask.py` sets and clears `needs-owner`; a comment counts only from the account running it or
one that can write to the repo. Closing the last ask removes the label and leaves the issue open.

## A store adapter

A runner with its own owner inbox can hold the asks instead. Its package ships `scripts/ask_store_adapter.py` in a
skill; `ask.py` finds it by that name and imports nothing from it. The adapter, run with `python3`:

- `selected`: exit 0 when it holds this checkout's asks, which it decides from its own settings (its runner is the one
  configured here); exit 10 when it does not. Any other exit refuses the `ask.py` call.
- `open|close|list|check ...`: `ask.py`'s own arguments, passed through with the adapter's output and exit code, so an
  adapter keeps the verbs, the JSON and the exit codes above.

With no adapter installed, the built-in stores serve.
