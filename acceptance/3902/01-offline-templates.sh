#!/bin/sh
# Every catalog template verifies offline and fails closed outside its schema; digest, attribution, audit and revocation hold (issue 3902).
exec uv run --no-sync pytest -q -p no:cacheprovider tests/host/test_osudo_templates.py tests/host/test_osudo_live_e2e.py
