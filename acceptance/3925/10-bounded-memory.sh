#!/bin/sh
# #3925: 60 MB of agy trajectory or Claude history, mirrored, rebuilt or scanned, adds less
# than 60 MB to the peak memory of the process that handles it.
set -e
exec uv run --no-sync pytest -q -s -p no:cacheprovider -p no:randomly --reruns 0 \
  tests/native/test_history_memory.py
