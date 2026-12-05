"""Session creation posts to the sessions API: direct, fallback, cwd fallback, named repo."""

import importlib.util
import sys
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "claude_cloud_acp", Path(__file__).with_name("claude_cloud_acp.py")
)
bridge = importlib.util.module_from_spec(_spec)
sys.modules["claude_cloud_acp"] = bridge
_spec.loader.exec_module(bridge)


def test_direct_creation(tmp_path):
    bridge.check_direct_creation(tmp_path)
