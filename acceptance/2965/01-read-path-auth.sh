#!/usr/bin/env bash
set -euo pipefail

uv run --no-sync pytest -q \
  tests/server/test_read_path_auth_perf.py \
  tests/server/test_device_auth.py::test_is_revoked_caches_within_ttl_and_invalidates_immediately \
  tests/stores/test_permission_store.py::test_resolve_access_cache_refuses_store_racing_a_write \
  tests/server/test_client_credentials.py::test_no_minted_token_shape_is_ever_cached \
  tests/server/test_client_credentials.py::test_scope_token_never_cached_so_no_path_bypass \
  tests/server/test_client_credentials.py::test_grant_id_token_still_hits_revocation_denylist \
  tests/server/test_host_session_recovery.py
