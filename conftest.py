"""Root pytest configuration: keep a run's temp inside the checkout."""

from __future__ import annotations

import os
from pathlib import Path

# pytest builds <root>/pytest-of-<user>/pytest-N from this variable, so runs
# (and xdist workers, which inherit the env) keep numbering and retention.
_TEMP_ROOT = Path(__file__).resolve().parent / "tmp"
_TEMP_ROOT.mkdir(exist_ok=True)
os.environ.setdefault("PYTEST_DEBUG_TEMPROOT", str(_TEMP_ROOT))
