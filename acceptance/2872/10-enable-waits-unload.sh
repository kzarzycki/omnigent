#!/bin/sh
# #2872: host enable on macOS bootstraps only after the old launchd job has unloaded, and a job
# that never unloads keeps its old plist; the existing launchd enable tests run with the new poll.
set -e
exec uv run --no-sync pytest -q -p no:cacheprovider -p no:randomly --reruns 0 tests/host/test_service.py -k enable
