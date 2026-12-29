#!/bin/sh
# Gate runs are classified as verifying/gate, not git, tracker or unknown work (issue 3896).
exec uv run --no-sync pytest -q -p no:cacheprovider tests/runtime/test_activity_metrics.py -k test_classifier_rules_compound_dominance_and_bounded_enums
