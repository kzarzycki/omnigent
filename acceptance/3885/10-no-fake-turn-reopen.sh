#!/bin/sh
# #3885: unsettled steps, from before a resume watermark or first seen in an open
# turn, never re-open a turn later; a genuinely new step still does.
set -e
exec uv run --no-sync pytest -q -p no:cacheprovider -p no:randomly --reruns 0 \
  tests/harnesses/antigravity_native/test_antigravity_native_reader.py \
  -k "resumed_unsettled_history or unsettled_burst or turn_active or turn_close_backstop or resumed_cascade"
