"""Importing approvals.py caches bytecode for no gatekeeper sibling: gatekeeper.py turns bytecode off before its first
`sibling()` load, so an installed skill's `scripts/` gains only the importer's own `.pyc`, which CPython writes before
any module code runs (#3786)."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "gatekeeper" / "scripts"


@pytest.mark.slow  # spawns a Python that compiles the gatekeeper uncached, as an installed skill's first import does
def test_importing_approvals_caches_no_sibling_bytecode(tmp_path: Path) -> None:
    scripts = tmp_path / "scripts"
    shutil.copytree(SCRIPTS, scripts, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    env = {k: v for k, v in os.environ.items() if k != "PYTHONDONTWRITEBYTECODE"}
    subprocess.run([sys.executable, "-c", "import approvals"], cwd=scripts, env=env, check=True)
    cached = sorted(path.name.split(".")[0] for path in (scripts / "__pycache__").glob("*.pyc"))
    assert cached == ["approvals"]
