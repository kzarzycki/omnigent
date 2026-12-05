#!/bin/sh
# Under the default owner the admin bypass and the existing permission tests are unchanged (issue 2874).
exec uv run --no-sync pytest -q -p no:cacheprovider tests/server/integration/test_sessions_permissions.py tests/server/test_admin_view.py tests/server/test_permissions.py -k 'not grant'
