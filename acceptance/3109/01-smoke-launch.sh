#!/bin/sh
# omnigent host smoke-launch: ok for a harness that stays up, failed with its error for one that exits, tmux's command-too-long for an over-cap prompt (issue 3109).
exec uv run --no-sync pytest -q -p no:cacheprovider --reruns 0 tests/host/test_smoke_launch.py
