#!/bin/sh
# Spec #3122 acceptance: under external auth a host without an account generation
# runs the owner's scheduled tasks, accounts mode and other registrations stay
# refused, and a failed or refused run reaches the owner's Inbox and supervisor.
set -eu
cd "$(git rev-parse --show-toplevel)"
git rev-parse HEAD
uv run --no-sync pytest -q -p no:cacheprovider \
  "tests/server/scheduled/test_fire.py::test_host_without_generation_is_accepted_only_under_external_auth" \
  "tests/server/test_host_registry.py::test_send_text_to_host_connected_without_generation" \
  "tests/db/test_account_authority.py::test_generation_captured_as_none_names_no_registration_under_external_auth" \
  tests/server/scheduled/test_failure_inbox.py \
  "tests/server/integration/test_scheduled_tasks_routes.py::test_failed_run_posts_one_inbox_card_to_the_owner"
