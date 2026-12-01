#!/usr/bin/env bash
# Look after an open sync PR (`sync/*` into mine) that sync-fork.sh left behind.
#   sync-pr.sh status  PR   one line: queued or not, hours since its head was committed;
#                           past SYNC_STALL_HOURS (24) it comments on the PR once per head.
#   sync-pr.sh refresh PR   merge origin/mine into the PR's branch and push it, but never
#                           while the PR is queued: a push drops `land` and Mergify's queue.
#   sync-pr.sh requeue PR   from a checkout of the PR's head, on the landing host: queue it
#                           with approvals.py once the go is on that head.
# Only the GitHub REST API is used by status, so a Claude cloud session can run it.
# Environment: SYNC_REPO (owner/name, default read from origin), SYNC_APPROVALS (the
# approvals.py command, default the gatekeeper skill's through uv), SYNC_STALL_HOURS.
set -euo pipefail

cmd=${1:?usage: sync-pr.sh status|refresh|requeue PR}
pr=${2:?PR number required}
cd "$(git rev-parse --show-toplevel)"
REPO=${SYNC_REPO:-$(git remote get-url origin | sed -E 's#^.*github\.com[:/]##; s#\.git$##')}
APPROVALS=${SYNC_APPROVALS:-uv run .claude/skills/gatekeeper/scripts/approvals.py}
STALL_HOURS=${SYNC_STALL_HOURS:-24}

# head ref, head sha and whether the PR carries loop:queued, tab separated.
read -r ref head queued < <(gh api "repos/$REPO/pulls/$pr" \
  --jq '[.head.ref, .head.sha, (([.labels[].name] | index("loop:queued")) != null)] | @tsv')
case $ref in sync/*) ;; *) echo "!! PR #$pr is not a sync PR (head $ref)" >&2; exit 2 ;; esac

case $cmd in
status)
  hours=$(gh api "repos/$REPO/commits/$head" \
    --jq '((now - (.commit.committer.date | fromdateiso8601)) / 3600 | floor)')
  state=$([ "$queued" = true ] && echo queued || echo "not queued")
  line="sync PR #$pr not landed yet ($state, head ${head:0:9} committed ${hours}h ago)"
  if [ "$hours" -ge "$STALL_HOURS" ]; then
    marker="<!-- fork-sync:stalled $head -->"
    if ! gh api "repos/$REPO/issues/$pr/comments" --paginate --jq '.[].body' | grep -qF "$marker"; then
      gh api "repos/$REPO/issues/$pr/comments" -f body="$marker
Stalled: this sync PR is $state and its head has stood for ${hours}h. Its next step is the owner's go on ${head:0:9}, then \`sync-pr.sh requeue $pr\` on the landing host. The daily sync cannot start another until it lands." >/dev/null
    fi
    line="$line, STALLED"
  fi
  echo "VERDICT: HOLD $line"
  ;;
refresh)
  [ "$queued" != true ] || { echo "!! PR #$pr is queued: a push would drop it from the queue. Remove loop:queued on purpose first." >&2; exit 1; }
  git fetch origin mine "$ref"
  git checkout -q -B "$ref" "origin/$ref"
  git merge --no-edit origin/mine || { echo "!! conflicts: resolve, 'git commit', rerun" >&2; exit 1; }
  git push origin "$ref"
  echo "==> $ref refreshed; the go on the old head no longer holds: ask for one on $(git rev-parse --short HEAD), then requeue"
  ;;
requeue)
  [ "$queued" != true ] || { echo "PR #$pr is already queued"; exit 0; }
  [ "$(git rev-parse HEAD)" = "$head" ] || { echo "!! run this from a checkout of the PR's head ${head:0:9}" >&2; exit 2; }
  # shellcheck disable=SC2086
  $APPROVALS check merge "$pr" || { echo "no go on ${head:0:9} yet: PR #$pr stays unqueued"; exit 1; }
  # shellcheck disable=SC2086
  $APPROVALS land "$pr" --only
  ;;
*) echo "!! unknown command: $cmd" >&2; exit 2 ;;
esac
