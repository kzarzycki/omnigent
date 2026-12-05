#!/bin/sh
# Deterministic host, frame, registry, tunnel and route checks for host-delegated live voice.
set -eu
uv run --no-sync pytest -q -o addopts='' \
  tests/host/test_voice.py \
  tests/host/test_frames.py \
  tests/server/test_host_registry.py \
  tests/server/routes/test_voice.py \
  tests/server/integration/test_host_tunnel_route.py
