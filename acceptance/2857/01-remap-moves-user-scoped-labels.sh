#!/bin/sh
# migrate-accounts-to-oidc moves pinned, muted and family-pinned label keys and turn_actor values (issue 2857).
exec uv run --no-sync pytest -q -p no:cacheprovider tests/server/test_identity_migration.py -k "label or turn_actor"
