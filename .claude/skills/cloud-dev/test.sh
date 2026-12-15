#!/bin/bash
# setup.sh against fake installers: a failed install logs the missing tools as
# FAILED; with every tool present it logs done. Both exit 0 (setup.sh says why).
# The uv step replaces a uv older than uv.toml requires, or logs FAILED and goes on.
# The pre-commit hook is installed from the repo root.
# The uv warm-up syncs with the Gate's flags from the repo root; a failed or
# timed-out warm-up is logged and still ends in done. A gh-quota shim that fails to
# fetch or its checksum is logged, installs nothing, and still ends in done.
set -u
here=$(cd "$(dirname "$0")" && pwd)
tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
# Policy check: the deployed approvals.py's `check setup` reads docs/agents/gatekeeper.md as the loop steps do.
# The working tree's policy is read, since a repo with an origin/<base> ref would read that ref's copy instead.
repo_root=$(cd "$here/../../.." && pwd)
approvals="$repo_root/.agents/plugins/gatekeeper/skills/gatekeeper/scripts/approvals.py"
policy_check() {  # policy_check <repo dir>: exit 0 when that repo's working-tree policy parses
  (cd "$1" && GATEKEEPER_POLICY_FROM_WORKING_TREE=1 uv run --no-sync --project "$repo_root" python "$approvals" check setup)
}
run() {  # run <bin dir>: setup.sh with only that dir on PATH, so installed tools can't count
  sed -e "s#/tmp/omnigent-dev-init.log#$tmp/init.log#" -e '/^export PATH=/d' \
    -e "s#/home/user#$tmp/user#g" -e 's#^warm_up_seconds=.*#warm_up_seconds=1#' "$here/setup.sh" > "$tmp/setup.sh"
  for tool in id head sleep grep sed sort cat mv sh mkdir cp touch mktemp sha256sum; do ln -sf "$(command -v "$tool")" "$1/"; done
  if command -v timeout >/dev/null; then ln -sf "$(command -v timeout)" "$1/"; else stand_in_timeout "$1/timeout"; fi
  rm -f "$tmp/init.log"
  HOME="$tmp/home" PATH="$1" "$BASH" "$tmp/setup.sh" >/dev/null 2>&1
}
# macOS has no GNU timeout: a stand-in for `timeout [-k N] SECS CMD...` that exits 124 on expiry.
stand_in_timeout() {
  cat > "$1" <<'PERL'
#!/usr/bin/perl
if ($ARGV[0] eq '-k') { shift; shift }
my $secs = shift;
my $pid = fork;
if (!$pid) { exec @ARGV or exit 127 }
$SIG{ALRM} = sub { kill 'KILL', $pid; waitpid $pid, 0; exit 124 };
alarm $secs; waitpid $pid, 0; exit($? >> 8);
PERL
  chmod +x "$1"
}
fake() { printf '#!/bin/bash\n%s\n' "$2" > "$1"; chmod +x "$1"; }
mkdir -p "$tmp/fail" "$tmp/ok" "$tmp/home" "$tmp/user/omnigent"
printf '[project]\nname = "omnigent"\n' > "$tmp/user/omnigent/pyproject.toml"; touch "$tmp/user/omnigent/uv.lock"
printf 'required-version = ">=0.13.4"\n' > "$tmp/user/omnigent/uv.toml"
for t in apt-get uv npm sudo; do fake "$tmp/fail/$t" "exit 42"; done
run "$tmp/fail"; rc=$?
[ "$rc" = 0 ] && grep -q "FAILED, missing: uv bwrap ssh-keygen pre-commit mise$" "$tmp/init.log" \
  && grep -q "gh-quota shim install failed" "$tmp/init.log" \
  || { echo "!! failed installs: exit $rc, log: $(cat "$tmp/init.log")"; exit 1; }
for t in apt-get npm sudo bwrap ssh-keygen mise; do fake "$tmp/ok/$t" "echo $t 1.0"; done
fake "$tmp/ok/pre-commit" "echo \"\$PWD \$*\" >> $tmp/hook.calls"
# curl fetches files whose sums don't match the pinned ones: the shim step must refuse them
fake "$tmp/ok/curl" 'while [ $# -gt 0 ]; do [ "$1" = -o ] && { echo tampered > "$2"; shift; }; shift; done'
# fake_uv <path> <version> <tag> <sync step>: logs "<tag> <args>" per call, records sync's context
fake_uv() {
  fake "$1" "echo \"$3 \$*\" >> $tmp/uv.calls; case \$1 in --version) echo \"uv $2 (fake)\";; sync) echo \"\$PWD \$OMNIGENT_SKIP_WEB_UI \$*\" > $tmp/sync.args; $4;; esac"
}
fake "$tmp/ok/python3" "touch $tmp/pip.ran; . $tmp/installer.sh"
fake_uv "$tmp/newuv" 0.13.8 new "exit 0"
printf 'mkdir -p "$HOME/.local/bin" && cp %s "$HOME/.local/bin/uv"\n' "$tmp/newuv" > "$tmp/installer.sh"
check() {  # check <case> <sync step of the fake uv> <expected warm-up log line> [old uv version]
  fake_uv "$tmp/ok/uv" "${4:-0.13.8}" old "$2"
  rm -f "$tmp/hook.calls"
  rm -rf "$tmp/sync.args" "$tmp/uv.calls" "$tmp/pip.ran" "$tmp/home/.local" "$tmp/home/.bashrc"
  printf '[ -z "$PS1" ] && return\n' > "$tmp/home/.bashrc"
  run "$tmp/ok"; rc=$?
  [ "$rc" = 0 ] && grep -q "init done: uv 0.13.8; bwrap 1.0; mise 1.0" "$tmp/init.log" && grep -q "$3" "$tmp/init.log" \
    && [ "$(cat "$tmp/sync.args" 2>/dev/null)" = "$tmp/user/omnigent true sync --locked --extra all --group test --group lint" ] \
    && [ "$(cat "$tmp/hook.calls" 2>/dev/null)" = "$tmp/user/omnigent install" ] \
    || { echo "!! $1: exit $rc, sync: $(cat "$tmp/sync.args" 2>/dev/null), log: $(cat "$tmp/init.log")"; exit 1; }
}
check "satisfying uv" "exit 0" "uv warm-up done in"
grep -q "gh-quota shim install failed" "$tmp/init.log" && [ ! -e "$tmp/home/.local/share/gh-quota" ] \
  || { echo "!! gh-quota: a checksum mismatch installed or went unlogged: $(cat "$tmp/init.log")"; exit 1; }
[ ! -e "$tmp/pip.ran" ] && ! grep -q '^new' "$tmp/uv.calls" && ! grep -q omnigent-dev "$tmp/home/.bashrc" \
  || { echo "!! satisfying uv was replaced"; exit 1; }
check "failed warm-up" "exit 3" "uv warm-up FAILED with exit 3"
check "timed-out warm-up" "exec sleep 5" "uv warm-up stopped after 1 s"
# an old uv: replaced, every later uv call is the new one, and shells get it first on PATH
check "old uv" "exit 0" "uv warm-up done in" 0.11.32
[ -e "$tmp/pip.ran" ] && ! grep -v -- '--version' "$tmp/uv.calls" | grep -q '^old' && grep -q '^new sync' "$tmp/uv.calls" \
  && grep -q '^new tool install' "$tmp/uv.calls" && [ "$(head -1 "$tmp/home/.bashrc")" = 'export PATH="$HOME/.local/bin:$PATH"  # omnigent-dev: uv for uv.toml' ] \
  || { echo "!! old uv: calls: $(cat "$tmp/uv.calls"), bashrc: $(cat "$tmp/home/.bashrc")"; exit 1; }
# an old uv whose replacement fails: logged FAILED naming uv, still exit 0
rm -rf "$tmp/home/.local" "$tmp/init.log"; fake_uv "$tmp/ok/uv" 0.11.32 old "exit 0"; fake "$tmp/ok/python3" "exit 22"
run "$tmp/ok"; rc=$?
[ "$rc" = 0 ] && grep -q "uv install failed" "$tmp/init.log" && grep -q "FAILED, missing: uv$" "$tmp/init.log" \
  || { echo "!! failed uv install: exit $rc, log: $(cat "$tmp/init.log")"; exit 1; }
echo "cloud-dev setup.sh: ok"
# fork-env.sh: the env var beats the overlay, the overlay fills in, and neither fails naming the overlay
printf 'OMNIGENT_BRIDGE_HOST=from-overlay\n' > "$tmp/overlay.env"  # pragma: allowlist secret
fe() { env -u OMNIGENT_BRIDGE_HOST -u OMNIGENT_DEV_ENVIRONMENT_ID OMNIGENT_FORK_OVERLAY="$tmp/overlay.env" "$@"; }
[ "$(fe "$here/fork-env.sh" OMNIGENT_BRIDGE_HOST)" = from-overlay ] \
  && [ "$(fe OMNIGENT_BRIDGE_HOST=from-env "$here/fork-env.sh" OMNIGENT_BRIDGE_HOST)" = from-env ] \
  && ! fe "$here/fork-env.sh" OMNIGENT_DEV_ENVIRONMENT_ID 2>"$tmp/err" && grep -q "$tmp/overlay.env" "$tmp/err" \
  || { echo "!! fork-env.sh: $(cat "$tmp/err" 2>/dev/null)"; exit 1; }
echo "cloud-dev fork-env.sh: ok"
bash "$here/gate-setup-test.sh" || exit 1
python3 "$here/affected-tests-test.py" || exit 1
bash "$here/run-affected-tests-test.sh" || exit 1
bash "$here/record-flakes-test.sh" || exit 1
bash "$here/queue-skip-test.sh" || exit 1
uv run --no-sync --project "$repo_root" python "$here/legacy-policy-test.py" "$repo_root" || exit 1
# the policy parses, and the same check fails on a copy whose working-tree `land.queue` is not one the pack
# knows while its origin/mine ref still holds the good policy (so it fails if the working-tree switch is dropped)
policy_check "$repo_root" >"$tmp/policy.log" 2>&1 || { cat "$tmp/policy.log"; exit 1; }
broken="$tmp/broken"; mkdir -p "$broken/docs/agents"; git -C "$broken" init -q
cp "$repo_root"/docs/agents/*.md "$broken/docs/agents/"
git -C "$broken" add -A
git -C "$broken" -c user.name=test -c user.email=test@example.com commit -q -m policy
git -C "$broken" update-ref refs/remotes/origin/mine HEAD
git -C "$broken" symbolic-ref refs/remotes/origin/HEAD refs/remotes/origin/mine
perl -pi -e 's/^  queue: mergify/  queue: bogus/' "$broken/docs/agents/gatekeeper.md"
if policy_check "$broken" >"$tmp/policy.log" 2>&1 || ! grep -q "land.queue" "$tmp/policy.log"; then
  echo "!! a broken policy block passed the policy check: $(cat "$tmp/policy.log")"; exit 1
fi
echo "gatekeeper policy: ok"
# .mergify.yml is the pack's template rendered with this fork's values, and every queue keeps `loop:hold` out
python3 "$here/render-mergify.py" --check || exit 1
mergify="$repo_root/.mergify.yml"
count() { grep -c -F -- "$1" "$mergify"; }  # count <line text>: how often it appears in .mergify.yml
[ "$(count '- -label = loop:hold')" = 6 ] || { echo "!! .mergify.yml: a queue or rule lacks -label = loop:hold"; exit 1; }
[ "$(count '- -head ~= ^sync/')" = 4 ] && [ "$(count '- head ~= ^sync/')" = 2 ] \
  || { echo "!! .mergify.yml: the default and solo queues/rules must exclude sync/* heads, the sync ones select them"; exit 1; }
echo "cloud-dev .mergify.yml: ok"
