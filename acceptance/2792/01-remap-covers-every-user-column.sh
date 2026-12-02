#!/bin/sh
# migrate-accounts-to-oidc rewrites every user-id column, in one transaction, and the rows keep working (issue 2792).
exec uv run --no-sync pytest -q -p no:cacheprovider tests/server/test_identity_migration.py
