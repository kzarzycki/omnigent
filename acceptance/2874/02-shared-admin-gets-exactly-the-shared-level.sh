#!/bin/sh
# Under grant an admin the owner shared a session with gets exactly the shared level (issue 2874).
exec uv run --no-sync pytest -q -p no:cacheprovider tests/server/integration/test_sessions_permissions.py -k grant_mode_admin_gets_exactly_the_shared_level
