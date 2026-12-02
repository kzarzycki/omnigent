#!/bin/sh
# Under grant an admin gets 403/404 on another user's session on every route class, and the owner's same request is not refused (issue 2874).
exec uv run --no-sync pytest -q -p no:cacheprovider tests/server/integration/test_sessions_permissions.py -k 'grant_mode_admin_is_denied or grant_mode_admin_is_refused_terminal_attach or invalid_admin_session_access'
