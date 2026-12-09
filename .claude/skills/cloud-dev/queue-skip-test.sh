#!/usr/bin/env bash
# queue-skip.sh against the pack's real `queue-select` in a scratch repo: a Mergify-shaped draft of one PR skips the
# tests only when origin holds a pass record of that PR's head tree and narrowed command. No record, a record of
# another tree (a pushed fix), or a record of another command runs them. A PR that edits its own `Affected tests:` line
# is read with the base's policy, so its record of the edited command skips nothing; a missing worktree runs the tests.
set -u
here=$(cd "$(dirname "$0")" && pwd)
repo_root=$(cd "$here/../../.." && pwd)
scripts="$repo_root/.agents/plugins/gatekeeper/skills/gatekeeper/scripts"
tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
fail() { echo "!! queue-skip: $*"; exit 1; }
export GIT_AUTHOR_NAME=t GIT_AUTHOR_EMAIL=t@example.com GIT_COMMITTER_NAME=t GIT_COMMITTER_EMAIL=t@example.com
git init -q --bare "$tmp/origin.git"
git clone -q "$tmp/origin.git" "$tmp/work" 2>/dev/null
cd "$tmp/work" || exit 1
git checkout -q -b mine
mkdir -p docs/agents; cp "$repo_root"/docs/agents/*.md docs/agents/
echo base > a.txt; git add -A; git commit -q -m base; git push -q origin mine
git fetch -q origin; git remote set-head origin mine >/dev/null
base=$(git rev-parse HEAD)
git checkout -q -b pr; echo change > p.txt; git add -A; git commit -q -m pr; pr_head=$(git rev-parse HEAD)
git checkout -q mine; git merge -q --no-ff pr -m "Merge of PR 7"; draft=$(git rev-parse HEAD)
git checkout -q --detach "$draft"
# record <head> <command suffix>: push the pass record of the PR's narrowed run on <head> (a variant `other` keys another command)
record() {  # record <head> [variant]: the policy is read from the base ref, as a real run reads it
  PYTHONPATH="$scripts" uv run -q --no-project --with PyYAML==6.0.3 python - "$1" "$base" "${2:-}" <<'PY'
import sys
import gatekeeper as g
head, point, variant = sys.argv[1:4]
with g.narrowed_to(point, head):
    command, _, env = g.narrowed_gate()
if variant:
    command = command[: -len(g.NARROWED)] + " " + variant + g.NARROWED
g.push_record({"head": head, "tree": g.tree_of(head), "command": command, "exit": 0, "env": env, "time": "2026-01-01T00:00:00Z"})
PY
}
skipped() {  # skipped: the skip line queue-skip.sh writes for the draft
  : > "$tmp/out"
  GITHUB_OUTPUT="$tmp/out" bash "$here/queue-skip.sh" "$draft" "$base" > "$tmp/log" 2>&1
  grep -h '^skip=' "$tmp/out"
}
[ "$(skipped)" = skip=false ] || fail "a PR with no record skipped: $(cat "$tmp/log")"
record "$pr_head" other || fail "could not push the other-command record"
[ "$(skipped)" = skip=false ] || fail "a record of another command skipped: $(cat "$tmp/log")"
record "$pr_head" || fail "could not push the record"
[ "$(skipped)" = skip=true ] || fail "a PR with a record did not skip: $(cat "$tmp/log")"
# a fix pushed after the record: the draft's PR head has another tree, so the old record proves nothing
git checkout -q pr; echo fix >> p.txt; git commit -qam fix; fixed=$(git rev-parse HEAD)
git checkout -q mine; git reset -q --hard "$base"; git merge -q --no-ff pr -m "Merge of PR 7"; draft=$(git rev-parse HEAD)
git checkout -q --detach "$draft"
[ "$(skipped)" = skip=false ] || fail "a record of an older head's tree skipped: $(cat "$tmp/log")"
record "$fixed" || fail "could not push the fixed head's record"
[ "$(skipped)" = skip=true ] || fail "the fixed head's record did not skip: $(cat "$tmp/log")"
# R2: a PR that edits its own `Affected tests:` line and records a pass of that command: the draft is read with the
# base's policy, so the record names another command and the tests run
git checkout -q -b own-policy "$base"
sed 's/^Affected tests:.*/Affected tests: echo own-policy/' docs/agents/loop.md > docs/agents/loop.md.new && mv docs/agents/loop.md.new docs/agents/loop.md; echo own > o.txt
git add -A; git commit -q -m "own policy"; own_head=$(git rev-parse HEAD)
git checkout -q mine; git reset -q --hard "$base"; git merge -q --no-ff own-policy -m "Merge of PR 8"; draft=$(git rev-parse HEAD)
git checkout -q --detach "$own_head"
GATEKEEPER_POLICY_FROM_WORKING_TREE=1 record "$own_head" || fail "could not push the own-policy record"
git checkout -q --detach "$draft"
[ "$(skipped)" = skip=false ] || fail "a PR that edits its own Affected tests line skipped: $(cat "$tmp/log")"
# F4: a draft head with no worktree fails closed
: > "$tmp/out3"
GITHUB_OUTPUT="$tmp/out3" bash "$here/queue-skip.sh" 0123456789abcdef0123456789abcdef01234567 "$base" > "$tmp/log3" 2>&1
[ "$(grep -h '^skip=' "$tmp/out3")" = skip=false ] || fail "a draft head with no worktree skipped: $(cat "$tmp/log3")"
grep -q 'no worktree' "$tmp/log3" || fail "the no-worktree path was not the one taken: $(cat "$tmp/log3")"
# a queue-select that errors never skips
QUEUE_SKIP_APPROVALS=/nonexistent GITHUB_OUTPUT="$tmp/out2" bash "$here/queue-skip.sh" "$draft" "$base" >/dev/null 2>&1
[ "$(grep -h '^skip=' "$tmp/out2")" = skip=false ] || fail "an erroring queue-select skipped"
echo "cloud-dev queue-skip.sh: ok"
