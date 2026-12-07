#!/usr/bin/env bash
# Bake the host update banner's "What's new" list: the commits of the range hosts
# might still run, newest first, as JSON for OMNIGENT_DEPLOY_CHANGELOG.
#
#   deploy/docker/make-changelog.sh [<since-ref> [<until-ref>]] > changelog.json
#
# Defaults: the last 200 commits up to HEAD. With <since-ref>, the range is every
# commit after it AND <since-ref> itself (the oldest build a host may still run must
# be in the list for its range to resolve), with no 200 cap. Run it where the repo
# has git (the server image has none), then mount the file into the server and point
# OMNIGENT_DEPLOY_CHANGELOG at it. Needs jq.
set -euo pipefail
since="${1:-}"
until="${2:-HEAD}"
if [ -n "$since" ]; then
  log_args=("${since}^..${until}")
else
  log_args=(-n 200 "$until")
fi
release_version() {
  local tags stable
  tags=$(git tag --points-at "$1" --list 'v*-mine.*')
  stable=$(printf '%s\n' "$tags" | grep -v -e '-next$' -e '^$' | sort -V | tail -n 1 || true)
  if [ -n "$stable" ]; then echo "$stable"; else printf '%s\n' "$tags" | grep -v '^$' | sort -V | tail -n 1 || true; fi
}
git log --first-parent --format='%H%x09%s' "${log_args[@]}" |
  while IFS=$'\t' read -r sha title; do
    printf '%s\t%s\t%s\n' "$sha" "$(release_version "$sha")" "$title"
  done |
  jq -R -s '{commits: (split("\n") | map(select(length > 0) | split("\t") | {sha: .[0], title: (.[2:] | join("\t"))} + (if .[1] != "" then {version: .[1]} else {} end)))}'
