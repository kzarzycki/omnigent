# Ledger

Known gaps left unfixed, one line each: what, where, guard, what would make it matter, issue.

- A `plan` mode's "was not set" line is lost if the bridge restarts after a failed first turn. Where: `integrations/claude-cloud-acp`, held in the bridge's memory. Guard: none. Matters if starts begin to name modes the bridge does not send. Issue: #3521.
- A burst of PR comments can cancel a pending `land` hand-over. Where: `.github/workflows/land-status.yml`, its workflow-level `concurrency` (as its source has it). Guard: `land` says the record is already on the PR and names the re-run. Matters if a queued PR is found without its `land` status. Issue: #3653.
