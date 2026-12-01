#!/usr/bin/env bash
# Bake the host update banner's "What's new" list: the commits of the range hosts
# might still run, newest first, as JSON for OMNIGENT_DEPLOY_CHANGELOG.
#
#   deploy/docker/make-changelog.sh [<since-ref> [<until-ref>]] > changelog.json
#
# Defaults: the last 200 commits up to HEAD. Run it where the repo has git (the
# server image has none), then mount the file into the server and point
# OMNIGENT_DEPLOY_CHANGELOG at it. Needs jq.
set -euo pipefail
since="${1:-}"
until="${2:-HEAD}"
range="${since:+${since}..}${until}"
git log --first-parent -n 200 --format='%H%x09%s' "$range" |
  jq -R -s '{commits: (split("\n") | map(select(length > 0) | split("\t") | {sha: .[0], title: .[1]}))}'
