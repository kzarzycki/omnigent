# Ledger

Known gaps left unfixed, one line each: what, where, guard, what would make it matter, issue.

- A `plan` mode's "was not set" line is lost if the bridge restarts after a failed first turn. Where: `integrations/claude-cloud-acp`, held in the bridge's memory. Guard: none. Matters if starts begin to name modes the bridge does not send. Issue: #3521.
