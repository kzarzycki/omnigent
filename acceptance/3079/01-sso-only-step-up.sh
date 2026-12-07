#!/bin/sh
# OMNIGENT_APPROVAL_STEP_UP=oidc: no passkey approval or enrolment, the SSO step-up checks auth_time and sends prompt=login; unset keeps passkeys (issue 3079).
exec uv run --no-sync pytest -q -p no:cacheprovider \
  "tests/server/test_approval_step_up.py::test_sso_only_server_refuses_every_passkey_path" \
  "tests/server/test_approval_step_up.py::test_oidc_step_up_approves_and_mints_a_grant" \
  "tests/server/test_approval_step_up.py::test_oidc_step_up_rejects_stale_auth_time" \
  "tests/server/test_approval_step_up.py::test_oidc_step_up_rejects_missing_auth_time" \
  "tests/server/test_approval_step_up.py::test_step_up_ticket_needs_an_auth_time" \
  "tests/server/test_approval_step_up.py::test_oidc_step_up_enrols_passkeys_on_a_passwordless_account" \
  "tests/server/test_approval_step_up.py::test_passkeys_allowed_reads_the_approval_step_up_setting" \
  "tests/server/test_approval_step_up.py::test_passkeys_allowed_refuses_an_unknown_value" \
  "tests/server/test_passkeys.py::test_create_app_wires_approval_broker_from_storage_location" \
  tests/cli/test_passkeys_cli.py
