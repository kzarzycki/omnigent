#!/bin/sh
# Under grant an admin keeps the members page and server settings, even with the admin view off (issue 2874).
exec uv run --no-sync pytest -q -p no:cacheprovider tests/server/integration/test_sessions_permissions.py tests/server/integration/test_accounts_auth_e2e.py -k "grant_session_access or keeps_server_settings or ignores_admin_view"
