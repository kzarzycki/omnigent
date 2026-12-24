"""A runner forked from the zygote finds what it imports already loaded."""

from __future__ import annotations

import signal
import sys
import time
from pathlib import Path

import httpx
import pytest
import yaml

from tests._helpers.server_runner import server_runner
from tests._helpers.session import bind_session_runner, bundle_files, post_session_bundle

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the zygote is POSIX only")

# Import what the zygote imports, then run the real runner and report, on a signal,
# what it loaded on top of that.
_RUNNER_BOOTSTRAP = """
import os, signal, sys
from omnigent.runner import _zygote

_zygote._import_runner_graph()
_zygote._import_deferred_graph()
baseline = set(sys.modules)

def report(*_):
    path = os.environ["NEW_MODULES_FILE"]
    with open(path + ".tmp", "w") as out:
        # A runner has no database: SQLAlchemy counts even if the zygote preloaded it.
        banned = {"sqlalchemy"} & set(sys.modules)
        out.write("\\n".join(sorted((set(sys.modules) - baseline) | banned)))
    os.replace(path + ".tmp", path)

signal.signal(signal.SIGURG, report)
from omnigent.runner._entry import main

main()
"""

# Packages a runner may load for itself. The database, the CEL stack and the
# tokenizer must never be added here.
_ALLOWED: frozenset[str] = frozenset()

_SPEC = {
    "spec_version": 1,
    "name": "zygote-imports",
    "executor": {"type": "omnigent", "config": {"harness": "claude-sdk"}},
    "os_env": {"type": "caller_process", "sandbox": {"type": "none"}},
}


def test_session_init_imports_little_beyond_the_zygote(tmp_path: Path) -> None:
    report = tmp_path / "new-modules.txt"
    with server_runner(tmp_path / "stack") as stack, httpx.Client(timeout=60) as client:
        stack.start_runner(bootstrap=_RUNNER_BOOTSTRAP, env={"NEW_MODULES_FILE": str(report)})
        created = post_session_bundle(
            client.post,
            f"{stack.base_url}/v1/sessions",
            bundle_files({"config.yaml": yaml.safe_dump(_SPEC).encode()}),
        )
        created.raise_for_status()
        body = created.json()
        session_id = body.get("session_id") or body["id"]
        bind_session_runner(client.patch, stack.base_url, session_id, stack.runner_id)
        assert stack.runner is not None
        deadline = time.monotonic() + 30
        while not report.exists():
            assert time.monotonic() < deadline, stack.log_tail()
            stack.runner.send_signal(signal.SIGURG)
            time.sleep(0.5)
        imported = report.read_text().split()

    unexpected = [name for name in imported if name.split(".")[0] not in _ALLOWED]
    assert not unexpected, f"{len(unexpected)} modules imported per runner: {unexpected}"
