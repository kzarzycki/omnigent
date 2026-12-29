#!/bin/sh
# #3906: the hint on a refused command, and an untouched run for an allowed one.
exec uv run pytest -q tests/host/test_osudo_wrapper.py
