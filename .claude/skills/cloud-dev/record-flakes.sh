#!/usr/bin/env bash
# Put each flake `approvals.py rerun-tests` named on its open `Flaky: <node id>` issue (a comment, or a new issue),
# and in the job summary. A flake is a "flake candidate" line of its output on a rerun it ended with its green line
# (the pack opens no issue itself). A flake whose issue call fails is written into this run's failed-tests.json, so
# the next run reruns it and files it again; this run then exits 1.
#
# Two limits keep one bad run from opening hundreds of issues, each of which the gate would then read as a known flake:
# - Evidence: the red head and this head may differ (a Mergify draft is a new commit), but nothing is filed when the
#   diff between them could be the fix: a shared fixture, config, dependency or workflow file, a file of a
#   candidate's own directory, or a diff that can't be read (a commit that isn't here, a test file that isn't there).
# - Cap: above MAX_INDIVIDUAL_FLAKES (default 5) candidates, the run opens one issue listing them, none per test, and
#   never writes them back into failed-tests.json. Its title doesn't start with `Flaky: `, so it grants no retry.
# Usage: record-flakes.sh <rerun-tests output> <this run's record directory>
# Env: GH_REPO, EARLIER_RUN, EARLIER_SHA, PR, HEAD_SHA, THIS_RUN; GITHUB_STEP_SUMMARY, MAX_INDIVIDUAL_FLAKES when set.
# Runs in the checkout that holds both heads.
set -uo pipefail
output=$1 record=$2
summary=${GITHUB_STEP_SUMMARY:-/dev/null}
work=$(mktemp -d); trap 'rm -rf "$work"' EXIT
grep -q '^rerun-tests: green: ' "$output" 2>/dev/null || exit 0
sed -n 's/^rerun-tests: flake candidate: //p' "$output" | awk '!seen[$0]++' > "$work/flakes"
[ -s "$work/flakes" ] || exit 0

# Prints why the change between the two heads could be what fixed the candidates; nothing when it can't be.
changed_evidence() {
  local sha path test dir
  for sha in "$EARLIER_SHA" "$HEAD_SHA"; do
    git cat-file -e "$sha^{commit}" 2>/dev/null || { echo "commit ${sha:-(none)} is not here, so the diff can't be read"; return; }
  done
  # --no-renames: a moved file counts under its old name too
  git diff --name-only --no-renames -z "$EARLIER_SHA" "$HEAD_SHA" -- > "$work/changed" 2>/dev/null ||
    { echo "git diff of the two heads failed"; return; }
  [ -s "$work/changed" ] || return
  while IFS= read -r -d '' path; do
    case "/$path" in
      */conftest.py | /tests/fixtures/* | /tests/_fixtures/* | /tests/helpers/* | /tests/_helpers/* | /tests/_*.py | \
        */pyproject.toml | */uv.lock | */uv.toml | */package*.json | */mise.toml | /.github/* | */pytest.ini | */setup.cfg)
        echo "\`$path\` changed (shared fixtures, config, dependencies or workflows)"; return ;;
    esac
  done < "$work/changed"
  while IFS= read -r test; do
    path=${test%%::*}
    git cat-file -e "$HEAD_SHA:$path" 2>/dev/null || { echo "\`$test\` names no file of this head"; return; }
    dir=$(dirname "$path")
    while IFS= read -r -d '' changed; do
      # a test directly under tests/ or the root shares only that directory's own files, not every package below it
      if [ "$(dirname "$changed")" = "$dir" ] || { [ "$dir" != tests ] && [ "$dir" != . ] && [[ $changed == "$dir"/* ]]; }; then
        echo "\`$changed\` changed, in the directory of \`$test\`"; return
      fi
    done < "$work/changed"
  done < "$work/flakes"
}
why=$(changed_evidence)
count=$(wc -l < "$work/flakes")
if [ -n "$why" ]; then
  echo "!! Flaky: nothing filed for $count candidate(s): $why"
  printf '### Flaky: nothing filed\n%s candidate(s) passed on the rerun of %s, but %s.\n' "$count" "$EARLIER_RUN" "$why" >> "$summary"
  exit 0
fi

max=${MAX_INDIVIDUAL_FLAKES:-5}
[[ $max =~ ^[0-9]+$ ]] || max=5
if [ "$count" -gt "$max" ]; then
  {
    echo "$count tests failed in $EARLIER_RUN (head $EARLIER_SHA) and passed on the rerun in $THIS_RUN (head $HEAD_SHA), for #$PR."
    echo "That is more than $max at once, so they share this issue: look for one common cause."
    echo
    echo "<details><summary>Flake candidates</summary>"
    echo
    echo '````'
    head -n 100 "$work/flakes" | cut -c1-300
    echo '````'
    echo
    echo "</details>"
    [ "$count" -le 100 ] || printf '\nThe first 100 of %s; the rest are in the run log: %s\n' "$count" "$THIS_RUN"
  } > "$work/body"
  # No retry through failed-tests.json: a lost report is cheaper than a rerun that floods again.
  url=$(gh api "repos/$GH_REPO/issues" -f title="Flake batch: $count tests passed on a rerun for #$PR" \
    -F body=@"$work/body" -f 'labels[]=bug' --jq .html_url < /dev/null) || url=
  if [ -n "$url" ]; then
    echo "Flaky: $count candidates: $url"
    printf '### Flaky: %s candidates in one issue\n%s\n' "$count" "$url" >> "$summary"
  else
    echo "!! Flaky: $count candidates: the aggregated issue was not filed; see the job summary"
    { echo "### Flaky: $count candidates, not filed (the GitHub call failed)"; cat "$work/body"; } >> "$summary"
  fi
  exit 0
fi

# Without the open issues a new one could duplicate one, so every flake waits for the next run instead.
listed=yes
gh api --paginate "repos/$GH_REPO/issues?state=open&per_page=100" \
  --jq '.[] | select(.pull_request | not) | [.number, .title] | @tsv' > "$work/open-issues" < /dev/null || listed=
echo "### Flaky: failed in $EARLIER_RUN, passed on this rerun" >> "$summary"
: > "$work/unfiled"
while IFS= read -r test; do
  title="Flaky: $test"
  body="Failed in $EARLIER_RUN (head $EARLIER_SHA) and passed on the rerun in $THIS_RUN (head $HEAD_SHA), for #$PR."
  number=$(TITLE="$title" awk -F'\t' '$2 == ENVIRON["TITLE"] || index($2, ENVIRON["TITLE"] " ") == 1 { print $1; exit }' "$work/open-issues")
  url=
  if [ -z "$listed" ]; then
    :
  elif [ -n "$number" ]; then
    url=$(gh api "repos/$GH_REPO/issues/$number/comments" -f body="$body" --jq .html_url < /dev/null) || url=
  else
    url=$(gh api "repos/$GH_REPO/issues" -f title="$title" -f body="$body" -f 'labels[]=bug' --jq .html_url < /dev/null) || url=
  fi
  if [ -n "$url" ]; then
    echo "Flaky: $test: $url"
    echo "- \`$test\`: $url" >> "$summary"
  else
    echo "!! Flaky: $test: not filed; recorded as failed so the next run reruns and files it"
    echo "- \`$test\`: not filed (the GitHub call failed); the next run reruns it" >> "$summary"
    echo "$test" >> "$work/unfiled"
  fi
done < "$work/flakes"
[ -s "$work/unfiled" ] || exit 0
python3 - "$record/failed-tests.json" "$work/unfiled" <<'PY'
import json, sys
path, unfiled = sys.argv[1], [t for t in open(sys.argv[2]).read().split("\n") if t]
try:
    failed = json.load(open(path))["failed"]
except (OSError, ValueError, KeyError):
    failed = []
json.dump({"failed": sorted(set(failed) | set(unfiled))}, open(path, "w"))
PY
exit 1
