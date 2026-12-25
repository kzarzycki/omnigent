# Ledger

Known gaps left unfixed, one line each: what, where, guard, what would make it matter, issue.

- A `plan` mode's "was not set" line is lost if the bridge restarts after a failed first turn. Where: `integrations/claude-cloud-acp`, held in the bridge's memory. Guard: none. Matters if starts begin to name modes the bridge does not send. Issue: #3521.
- A burst of PR comments can cancel a pending `land` hand-over. Where: `.github/workflows/land-status.yml`, its workflow-level `concurrency` (as its source has it). Guard: `land` says the record is already on the PR and names the re-run. Matters if a queued PR is found without its `land` status. Issue: #3653.
- A transcript rewritten in place with a same-length edit in the middle, then grown, is read as appended: usage and spawn ids stay stale. Where: `omnigent/harnesses/claude_native/transcript_reader.py`, which checks identity, size and the edges of the consumed part. Guard: restarts on shrink, replacement and changed edges; an edit that changes a length shifts the tail. Matters if Claude Code starts editing records in place. Issue: #3651.
- One transcript's reader state has no cap of its own (over 16,384 Agent calls or 65,536 responses stay resident). Where: `omnigent/harnesses/claude_native/transcript_reader.py`. Guard: the shared limit drops other transcripts first. Matters if a runner's footprint is traced to one session's reader state. Issue: #3651.
