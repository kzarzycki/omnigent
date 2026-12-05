#!/usr/bin/env bash
# Whether a Mergify draft's gate run may skip its tests: the pack's `approvals.py queue-select` (R6) on the
# draft, checked out at <draft head> in its own worktree. It prints the commands the batch must run, none when
# every PR has an `affected-tests --record` pass for its head's tree and command. The policy comes from the
# base, never the PR's own tree. Skip only on exit 0 and no command; a refusal, an error, no worktree or any
# command to run means the tests run.
# usage: queue-skip.sh <draft head> <base>      Writes skip=true|false to $GITHUB_OUTPUT.
set -u
head=${1:?draft head} base=${2:?base}
here=$(cd "$(dirname "$0")" && pwd)
approvals=${QUEUE_SKIP_APPROVALS:-$here/../../../.agents/plugins/gatekeeper/skills/gatekeeper/scripts/approvals.py}
work=$(mktemp -d)
trap 'git worktree remove --force "$work/draft" >/dev/null 2>&1; rm -rf "$work"' EXIT
skip=false
if git worktree add -q --detach "$work/draft" "$head"; then
  selected=$(cd "$work/draft" && uv run "$approvals" queue-select "$base")
  code=$?
  if [ "$code" = 0 ] && [ -z "$(printf '%s' "$selected" | tr -d '[:space:]')" ]; then skip=true; fi
  echo "queue-skip: queue-select exit $code, commands to run: $(printf '%s' "$selected" | grep -c .)"
else
  echo "queue-skip: no worktree at $head: the tests run"
fi
echo "queue-skip: skip=$skip"
[ -z "${GITHUB_OUTPUT:-}" ] || echo "skip=$skip" >> "$GITHUB_OUTPUT"
exit 0
