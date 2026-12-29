#!/bin/sh
# #3925: a history decoded or rebuilt piece by piece gives what handling all of it at once
# does, wherever it is cut, and what is not JSON is still refused.
set -e
uv run --no-sync pytest -q -p no:cacheprovider -p no:randomly --reruns 0 \
  tests/native/test_bounded_json.py \
  tests/harnesses/claude_native/test_claude_native_paged_resume.py
exec uv run --no-sync pytest -q -p no:cacheprovider -p no:randomly --reruns 0 \
  tests/harnesses/antigravity_native/test_antigravity_native_rpc.py \
  tests/harnesses/antigravity_native/test_antigravity_native_reader.py \
  -k "get_trajectory_steps or resumed or skipped or (stream and not reupgrades)"
