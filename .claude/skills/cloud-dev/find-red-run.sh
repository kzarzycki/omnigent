#!/usr/bin/env bash
# The PR's newest red gate run (this run's earlier attempts included), and whether this shard already passed in it.
# - passed=<red run's URL>: this shard's job was green there, on this checkout's tree, and every file changed since
#   this base was changed since the red run's base too. The gate skips the shard's checks. Its job is then green on
#   the same tree, so the next retry skips it again; it uploads no failed-tests record.
# - failed, run, sha, pr: the inputs of `approvals.py rerun-tests` and record-flakes.sh.
# - nothing: no red run, or no record in it. The full selection runs.
# "Passed" is the job's own conclusion, never an empty failed-tests.json, which a run stopped by its time limit also
# writes. Any doubt (no such job, another shard count, an unreadable tree, an API error) doesn't skip.
# Usage: find-red-run.sh <directory for the red run's records>
# Env: GH_REPO, GITHUB_OUTPUT, GITHUB_SERVER_URL, TITLE (Mergify's draft title), BASE_SHA, SHARD (0-based), SHARDS;
# GITHUB_STEP_SUMMARY when set. Runs in the merge commit the checks test.
set -uo pipefail
red=$1
summary=${GITHUB_STEP_SUMMARY:-/dev/null}
work=$(mktemp -d); trap 'rm -rf "$work"' EXIT
full() { echo "$1: the full selection runs."; exit 0; }

# ponytail: the PR number comes from Mergify's draft title ("merge queue: checking #<n> on ...").
pr=$(printf '%s\n' "$TITLE" | sed -n 's/.*checking #\([0-9][0-9]*\).*/\1/p' | head -1)
[ -n "$pr" ] || full "No PR number in the title '$TITLE'"
gh run list --workflow gate.yml --status failure --limit 100 --json databaseId,displayTitle,headSha,headBranch \
  --jq ".[] | select(.displayTitle | test(\"checking #$pr([^0-9]|\$)\")) | [.databaseId, .headSha, .headBranch] | @tsv" \
  > "$work/runs" < /dev/null || full "Can't list the red gate runs"
IFS=$'\t' read -r run sha branch < "$work/runs" || full "No red gate run for #$pr"
git fetch --no-tags origin "$sha" < /dev/null || full "Can't fetch the red head $sha"
url="$GITHUB_SERVER_URL/$GH_REPO/actions/runs/$run"

# Prints why this shard must run; nothing when the red run proves it.
unproved() {
  local base tree head_tree jobs
  jobs=$(gh api "repos/$GH_REPO/actions/runs/$run/jobs?per_page=100" \
    --jq '.jobs[] | select(.name | test("^tests \\(shard [0-9]+\\)$")) | [.name, .conclusion] | @tsv' < /dev/null) ||
    { echo "its jobs can't be read"; return; }
  [ "$(grep -c . <<< "$jobs")" = "$SHARDS" ] || { echo "it didn't have $SHARDS shards"; return; }
  grep -qxF "tests (shard $SHARD)"$'\tsuccess' <<< "$jobs" || { echo "this shard didn't pass there"; return; }
  # The owner in `head` leaves out a fork's PR.
  base=$(gh api -X GET "repos/$GH_REPO/pulls" -f state=all -f head="${GH_REPO%%/*}:$branch" \
    --jq ".[] | select(.head.sha == \"$sha\") | .base.sha" < /dev/null) && [ -n "$base" ] ||
    { echo "its base can't be read"; return; }
  # A run tests its head merged into its base, so that merge's tree is compared, not the head's own.
  tree=$(git merge-tree --write-tree "$base" "$sha" 2> /dev/null) && head_tree=$(git rev-parse "HEAD^{tree}") ||
    { echo "its tree can't be read"; return; }
  [ "$tree" = "$head_tree" ] || { echo "it tested another tree"; return; }
  git diff --name-only --no-renames "$base" HEAD > "$work/covered" &&
    git diff --name-only --no-renames "$BASE_SHA" HEAD > "$work/changed" ||
    { echo "the changed files can't be read"; return; }
  awk 'FILENAME == ARGV[1] { covered[$0]; next } !($0 in covered) { exit 1 }' "$work/covered" "$work/changed" ||
    echo "the base moved and adds a changed file"
}
why=$(unproved)
if [ -z "$why" ]; then
  echo "Shard $SHARD passed in $url on the same tree: its checks are skipped."
  echo "Shard $SHARD skipped: it passed in [gate run $run]($url) on the same tree." >> "$summary"
  echo "passed=$url" >> "$GITHUB_OUTPUT"
  exit 0
fi
echo "Shard $SHARD runs: red run $run doesn't prove it ($why)."

gh run download "$run" --pattern "failed-tests-shard-$SHARD-attempt-*" --dir "$red" < /dev/null ||
  full "No failed-tests record of shard $SHARD in red run $run"
failed=$(find "$red" -name failed-tests.json | sort -V | tail -1)
[ -n "$failed" ] || full "Red run $run left no failed tests"
echo "Rerunning after $url (head $sha)." >> "$summary"
{ echo "failed=$failed"; echo "run=$url"; echo "sha=$sha"; echo "pr=$pr"; } >> "$GITHUB_OUTPUT"
