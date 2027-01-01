#!/usr/bin/env bash
# find-red-run.sh with a fake gh, in a clone shaped like a Mergify draft's checkout (its head merged into its base):
# a shard that passed in the PR's last red run on the same tree is skipped, and any doubt runs it in full.
set -u
here=$(cd "$(dirname "$0")" && pwd)
gate="$here/../../../.github/workflows/gate.yml"
tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
fail() { echo "!! find-red-run: $*"; exit 1; }
export GIT_AUTHOR_NAME=t GIT_AUTHOR_EMAIL=t@example.invalid GIT_COMMITTER_NAME=t GIT_COMMITTER_EMAIL=t@example.invalid
mkdir "$tmp/bin" "$tmp/gh"
# gh answers from $GH_DIR: runs.json, jobs-<run>.json, pulls.json and records/<run>/<artifact>/; it applies the real
# --jq filters, and GH_FAILS (runs, jobs, pulls) makes that call fail.
cat > "$tmp/bin/gh" <<'EOF'
#!/bin/bash
args="$*" jq='' dir='' pattern='' head=''
while [ $# -gt 0 ]; do
  case "$1" in --jq) jq=$2; shift ;; --dir) dir=$2; shift ;; --pattern) pattern=$2; shift ;; head=*) head=${1#head=} ;; esac
  shift
done
answer() {
  [ "${GH_FAILS:-}" != "$1" ] || { echo "HTTP 502" >&2; exit 1; }
  jq -r "$jq" "$2"
}
case "$args" in
  "run list --workflow gate.yml --status failure "*) answer runs "$GH_DIR/runs.json" ;;
  "api repos/o/r/actions/runs/"*"/jobs?"*) run=${args#*/runs/}; answer jobs "$GH_DIR/jobs-${run%%/*}.json" ;;
  "api -X GET repos/o/r/pulls "*)
    jq --arg head "$head" '[.[] | select(.head.label == $head)]' "$GH_DIR/pulls.json" > "$GH_DIR/found.json"
    answer pulls "$GH_DIR/found.json" ;;
  "run download "*)
    run=${args#run download } found=''
    for artifact in "$GH_DIR/records/${run%% *}"/$pattern; do
      [ -d "$artifact" ] && mkdir -p "$dir" && cp -R "$artifact" "$dir/" && found=1
    done
    [ -n "$found" ] || { echo "no artifact matches $pattern" >&2; exit 1; } ;;
  *) echo "unexpected gh $args" >&2; exit 9 ;;
esac
EOF
chmod +x "$tmp/bin/gh"

# origin: PR 5 changes p.txt, stacked on PR 4, which changes a.txt and lands on mine between the two runs.
git init -q -b mine "$tmp/origin"
git -C "$tmp/origin" config uploadpack.allowAnySHA1InWant true
cd "$tmp/origin" || exit 1
echo base > base.txt; git add -A; git commit -qm base; base0=$(git rev-parse HEAD)
git checkout -qb pr5; echo p > p.txt; git add -A; git commit -qm "pr 5"
git checkout -qb red mine; echo a > a.txt; git add -A; git commit -qm "Merge of PR 4"
git merge -q --no-ff -m "Merge of PR 5" pr5; red=$(git rev-parse HEAD)
git checkout -q mine; echo a > a.txt; git add -A; git commit -qm "pr 4, squashed"; base1=$(git rev-parse HEAD)
git checkout -qb retry; git merge -q --no-ff -m "Merge of PR 5" pr5; retry=$(git rev-parse HEAD)
git checkout -qb fixed; echo fix >> p.txt; git commit -qam fix; fixed=$(git rev-parse HEAD)
# a base that lacks base.txt's last change, so the same tree differs from it in one more file
git checkout -qb older "$base1"; echo other > base.txt; git commit -qam other; base_more=$(git rev-parse HEAD)
git checkout -qb more; git checkout -q "$retry" -- . ; git commit -qm "Merge of PR 5"; more=$(git rev-parse HEAD)
git clone -q "$tmp/origin" "$tmp/work" 2> /dev/null; cd "$tmp/work" || exit 1

# red_run <id> <head> <base> <conclusion of shard 0> <of shard 1> ...: the PR's newest red run, with an empty
# failed-tests record for each shard, as a green shard and one stopped by its time limit both leave
red_run() {
  local id=$1 head=$2 base=$3 shard=0 conclusion; shift 3
  [ -e "$tmp/gh/runs.json" ] || { echo '[]' > "$tmp/gh/runs.json"; echo '[]' > "$tmp/gh/pulls.json"; }
  jq --argjson id "$id" --arg head "$head" '[{databaseId: $id, headSha: $head, headBranch: "mergify/merge-queue/\($id)",
    displayTitle: "merge queue: batch b checking #5 on mine"}] + .' "$tmp/gh/runs.json" > "$tmp/new" && mv "$tmp/new" "$tmp/gh/runs.json"
  jq --argjson id "$id" --arg head "$head" --arg base "$base" '. + [{head: {sha: $head, label: "o:mergify/merge-queue/\($id)"},
    base: {sha: $base}}]' "$tmp/gh/pulls.json" > "$tmp/new" && mv "$tmp/new" "$tmp/gh/pulls.json"
  echo '{"jobs": [{"name": "gate", "conclusion": "failure"}, {"name": "native harness guard", "conclusion": "success"}]}' > "$tmp/gh/jobs-$id.json"
  for conclusion in "$@"; do
    jq --arg name "tests (shard $shard)" --arg conclusion "$conclusion" '.jobs += [{name: $name, conclusion: $conclusion}]' \
      "$tmp/gh/jobs-$id.json" > "$tmp/new" && mv "$tmp/new" "$tmp/gh/jobs-$id.json"
    mkdir -p "$tmp/gh/records/$id/failed-tests-shard-$shard-attempt-1"
    echo '{"failed": []}' > "$tmp/gh/records/$id/failed-tests-shard-$shard-attempt-1/failed-tests.json"
    shard=$((shard + 1))
  done
}
fresh() { rm -rf "$tmp/gh"; mkdir "$tmp/gh"; }
# find_red <shard> <draft head> <base> [VAR=value ...]: one shard's step in the draft's merge commit
find_red() {
  local shard=$1 head=$2 base=$3; shift 3
  git checkout -q --detach "$base" && git merge -q --no-ff -m "Merge $head into $base" "$head" || fail "no merge commit"
  rm -rf "$tmp/red" "$tmp/out" "$tmp/summary"; : > "$tmp/out"; : > "$tmp/summary"
  env PATH="$tmp/bin:$PATH" GH_DIR="$tmp/gh" GH_REPO=o/r GITHUB_SERVER_URL=https://github.example GITHUB_OUTPUT="$tmp/out" \
    GITHUB_STEP_SUMMARY="$tmp/summary" TITLE="merge queue: batch c checking #5 on mine" BASE_SHA="$base" SHARD="$shard" \
    SHARDS=3 "$@" bash "$here/find-red-run.sh" "$tmp/red" > "$tmp/log" 2>&1 || fail "the step failed: $(cat "$tmp/log")"
}
skips() {  # skips <case> <red run>: the last find_red skipped its shard, and its summary links that run
  [ "$(cat "$tmp/out")" = "passed=https://github.example/o/r/actions/runs/$2" ] || fail "$1: not skipped: $(cat "$tmp/log" "$tmp/out")"
  grep -qF "[gate run $2](https://github.example/o/r/actions/runs/$2)" "$tmp/summary" || fail "$1: the summary links no run: $(cat "$tmp/summary")"
}
runs() {  # runs <case> <reason in the log> [full]: it didn't skip; it reruns from the record, or "full" has no outputs
  ! grep -q '^passed=' "$tmp/out" && ! grep -q skipped "$tmp/summary" || fail "$1: skipped"
  grep -qF "$2" "$tmp/log" || fail "$1: ran for another reason: $(cat "$tmp/log")"
  if [ "${3:-}" = full ]; then [ ! -s "$tmp/out" ] || fail "$1: left outputs: $(cat "$tmp/out")"
  else grep -q "^failed=$tmp/red/.*/failed-tests.json$" "$tmp/out" && grep -q '^run=https://github.example/o/r/actions/runs/' "$tmp/out" &&
    grep -q '^sha=[0-9a-f]\{40\}$' "$tmp/out" && grep -qx 'pr=5' "$tmp/out" || fail "$1: no rerun inputs: $(cat "$tmp/out" "$tmp/log")"; fi
}

fresh; red_run 101 "$red" "$base0" success failure success
find_red 0 "$red" "$base0"; skips "same draft" 101
find_red 0 "$retry" "$base1"; skips "another commit on a moved base, same tree" 101
# shard 1's record is empty, as its time limit leaves it: only the job's conclusion tells
find_red 1 "$retry" "$base1"; runs "a red shard with an empty failed list" "this shard didn't pass there"
echo '{"failed": ["tests/a.py::t"]}' > "$tmp/gh/records/101/failed-tests-shard-1-attempt-1/failed-tests.json"
find_red 1 "$retry" "$base1"; runs "a shard that failed" "this shard didn't pass there"
find_red 0 "$fixed" "$base1"; runs "another tree" "it tested another tree"
find_red 0 "$more" "$base_more"; runs "a base that adds a changed file" "the base moved and adds a changed file"
# a red run whose base already had the whole tree covers no file, so any file a moved base adds runs the shard
fresh; red_run 101 "$retry" "$retry" success failure success
find_red 0 "$retry" "$retry"; skips "no changed file in either run" 101
find_red 0 "$more" "$base_more"; runs "a base that adds the only changed file" "the base moved and adds a changed file"
fresh; red_run 101 "$red" "$base0" success failure success
find_red 0 "$retry" "$base1" SHARDS=4; runs "another shard count" "it didn't have 4 shards"
find_red 3 "$retry" "$base1"; runs "no such shard" "this shard didn't pass there" full
find_red 0 "$retry" "$base1" GH_FAILS=jobs; runs "a jobs API error" "its jobs can't be read"
find_red 0 "$retry" "$base1" GH_FAILS=pulls; runs "a pulls API error" "its base can't be read"
find_red 0 "$retry" "$base1" GH_FAILS=runs; runs "a run list error" "Can't list the red gate runs" full
find_red 0 "$retry" "$base1" TITLE="merge queue: checking #55 on mine"; runs "another PR" "No red gate run for #55" full
find_red 0 "$retry" "$base1" BASE_SHA=0123456789abcdef0123456789abcdef01234567; runs "an unreadable base" "the changed files can't be read"
find_red 0 "$retry" "$base1" TITLE="a PR of a person"; runs "no PR number" "No PR number in the title" full
sed -i.bak 's/#5 /#55 /' "$tmp/gh/runs.json"
find_red 0 "$retry" "$base1"; runs "only a red run of a PR whose number starts alike" "No red gate run for #5" full
# the red run's PR by commit, not by branch alone; and its base must be here to read the tree
fresh; red_run 101 "$red" "$base0" success failure success; jq '.[0].head.sha = "0"' "$tmp/gh/pulls.json" > "$tmp/new"; mv "$tmp/new" "$tmp/gh/pulls.json"
find_red 0 "$retry" "$base1"; runs "a PR at another head" "its base can't be read"
fresh; red_run 101 "$red" 0123456789abcdef0123456789abcdef01234567 success failure success
find_red 0 "$retry" "$base1"; runs "a base that isn't here" "its tree can't be read"
fresh; red_run 101 0123456789abcdef0123456789abcdef01234567 "$base0" success failure success
find_red 0 "$retry" "$base1"; runs "a red head that can't be fetched" "Can't fetch the red head" full
fresh; echo '[]' > "$tmp/gh/runs.json"
find_red 0 "$retry" "$base1"; runs "no red run" "No red gate run for #5" full

# three runs on one tree: shard 0 is skipped in the second, where shard 2 fails, and again in the third
fresh; red_run 101 "$red" "$base0" success failure success
find_red 0 "$retry" "$base1"; skips "second run" 101
red_run 102 "$retry" "$base1" success success failure
rm -r "$tmp/gh/records/102/failed-tests-shard-0-attempt-1"  # a skipped shard uploads none
find_red 0 "$retry" "$base1"; skips "third run" 102
find_red 1 "$retry" "$base1"; skips "a shard the second run proved" 102
find_red 2 "$retry" "$base1"; runs "the shard red in the second run" "this shard didn't pass there"

# gate.yml: the shard jobs carry the name the script looks for, and "passed" skips the checks
grep -qxF '    name: tests (shard ${{ matrix.shard }})' "$gate" || fail "gate.yml names its shard jobs otherwise"
grep -A1 -xF '      - name: Run the checks' "$gate" | grep -qF "&& steps.earlier.outputs.passed == ''" || fail "gate.yml runs a passed shard's checks"
grep -qF 'run: bash .claude/skills/cloud-dev/find-red-run.sh "$RUNNER_TEMP/red-run"' "$gate" || fail "gate.yml doesn't run find-red-run.sh"
echo "cloud-dev find-red-run.sh: ok"
