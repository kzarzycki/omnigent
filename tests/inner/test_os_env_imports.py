"""A helper without egress rules must not pay for the egress proxy's imports."""

from __future__ import annotations

import subprocess
import sys

_PROBE = """
import sys
import omnigent.inner.os_env

heavy = ("cryptography", "httpx", "omnigent.inner.egress")
print(*sorted(m for m in sys.modules if any(m == h or m.startswith(h + ".") for h in heavy)))
"""


def test_importing_the_helper_loads_no_egress_proxy() -> None:
    """A fresh interpreter, since this test process has long since imported all three."""
    probe = subprocess.run(
        [sys.executable, "-c", _PROBE], capture_output=True, text=True, check=True
    )
    assert probe.stdout.split() == []
