#!/bin/sh
# A queue retry skips a shard that passed in the red run on the same tree, across three runs; any doubt runs it in full.
set -eu
bash .claude/skills/cloud-dev/find-red-run-test.sh
