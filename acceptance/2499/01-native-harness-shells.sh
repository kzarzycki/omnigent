#!/bin/sh
# A custom agent on a native harness gets the host's shells; a non-native agent keeps its spec terminals (issue 2499).
exec uv run --no-sync pytest -q -p no:cacheprovider \
  tests/server/integration/test_sessions_endpoints.py::test_session_agent_terminals_follow_selected_host \
  tests/server/integration/test_sessions_endpoints.py::test_host_shell_inventory_miss_returns_wrong_replica \
  tests/runner/test_runner_entry.py::test_apply_host_interactive_shells_only_replaces_native_wrappers \
  tests/runner/test_session_resources.py::test_create_terminal_rejects_unavailable_native_shell \
  tests/test_native_coding_agents.py::test_native_coding_agent_for_spec_follows_harness_not_name \
  tests/server/integration/test_sessions_endpoints.py::test_session_agent_endpoint_stays_up_when_spec_is_unreadable \
  tests/server/integration/test_sessions_endpoints.py::test_sub_agent_session_shells_follow_the_sub_agents_harness \
  tests/server/test_session_effective_spec.py
