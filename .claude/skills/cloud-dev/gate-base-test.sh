#!/bin/bash
# gate.yml's own "Run the checks" script on a Mergify-shaped draft: the base it hands the test selection is the
# draft's `mine` base, so a batch stacked on a PR queued ahead selects that PR's files too (Mergify merges it
# when the later draft passes). A fake `mise` records the base and the files changed since it.
set -u
root=$(cd "$(dirname "$0")/../../.." && pwd)
tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
fail() { echo "!! gate-base: $*"; exit 1; }

awk '/- name: Run the checks$/ {step=1} step && /^        run: \|$/ {body=1; next}
     body && /^      [^ ]/ {exit} body {sub(/^          /, ""); print}' \
  "$root/.github/workflows/gate.yml" > "$tmp/step.sh"
grep -q 'mise run check-fast' "$tmp/step.sh" || fail "no 'Run the checks' script in gate.yml"

mkdir "$tmp/bin" "$tmp/repo"
printf '#!/bin/bash\n[ "$2" = check-fast ] && git diff --name-only "$GATE_BASE" HEAD > "%s/changed"\nexit 0\n' "$tmp" > "$tmp/bin/mise"
chmod +x "$tmp/bin/mise"
cd "$tmp/repo" || exit 1
git init -q -b mine && git config user.email t@t && git config user.name t && git config commit.gpgsign false
git commit -qm base --allow-empty
base=$(git rev-parse HEAD)
merge_pr() {  # merge_pr <n>: PR <n> (one file) merged onto the draft as Mergify does
  local onto; onto=$(git rev-parse HEAD)
  git checkout -q -b "pr$1" "$base" && echo x > "pr$1" && git add "pr$1" && git commit -qm "pr $1"
  git checkout -q --detach "$onto" && git merge -q --no-ff -m "Merge of PR $1" "pr$1"
}
check() {  # check <case> <draft title> <expected changed files>
  rm -f "$tmp/changed"
  BASE_SHA=$base DRAFT_HEAD=$(git rev-parse HEAD) DRAFT_TITLE=$2 AFFECTED_TESTS_SHARD=0 EARLIER_FAILED= \
    PATH="$tmp/bin:$PATH" bash -e "$tmp/step.sh" > "$tmp/log" 2>&1 || fail "$1: the step failed: $(cat "$tmp/log")"
  got=$(tr '\n' ' ' < "$tmp/changed")
  [ "$got" = "$3" ] || fail "$1: selected from '$got', expected '$3'"
}
merge_pr 1
check "one PR" "merge queue: checking #1 on mine" "pr1 "
merge_pr 2
check "stacked on a PR ahead" "merge queue: checking #2 on mine, stacked on #1" "pr1 pr2 "
echo "cloud-dev gate-base: ok"
