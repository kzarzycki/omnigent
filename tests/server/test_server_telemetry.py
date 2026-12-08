"""The server's own telemetry setup, shared by ``omnigent server`` and the deploy entrypoints."""

from __future__ import annotations

import ast
import importlib
import sys
from pathlib import Path

import pytest

from omnigent.runtime import telemetry
from omnigent.server import server_telemetry
from omnigent.server.harness_telemetry import export_excluded

_REPO_ROOT = Path(__file__).resolve().parents[2]


def test_setup_names_the_server_filters_excluded_sessions_and_bridges_its_loggers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, object]] = []
    monkeypatch.setattr(telemetry, "init", lambda name=None: calls.append(("init", name)))
    monkeypatch.setattr(
        telemetry, "set_session_export_filter", lambda f: calls.append(("filter", f))
    )
    monkeypatch.setattr(
        telemetry, "attach_log_bridge", lambda names=(): calls.append(("bridge", tuple(names)))
    )

    server_telemetry.setup_server_telemetry()

    assert calls == [
        ("init", "omni-server"),
        ("filter", export_excluded),
        (
            "bridge",
            ("omnigent", "omnigent_ui_sdk", "uvicorn", "uvicorn.error", "uvicorn.access"),
        ),
    ]


def _calls(source: str) -> set[str]:
    """Dotted names of every function call in *source*, comments aside."""
    names = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name):
                names.add(func.id)
            elif isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
                names.add(f"{func.value.id}.{func.attr}")
    return names


@pytest.mark.parametrize(
    "launcher", ["omnigent/cli.py", "deploy/docker/entrypoint.py", "deploy/databricks/src/app.py"]
)
def test_each_server_launcher_sets_telemetry_up_through_the_shared_function(launcher: str) -> None:
    """No launcher keeps its own copy of the setup, so the paths can't drift again."""
    calls = _calls((_REPO_ROOT / launcher).read_text(encoding="utf-8"))

    assert "setup_server_telemetry" in calls
    assert not calls & {"telemetry.init", "telemetry.set_session_export_filter"}


def test_the_docker_entrypoint_still_imports_without_side_effects() -> None:
    sys.path.insert(0, str(_REPO_ROOT))
    try:
        module = importlib.import_module("deploy.docker.entrypoint")
    finally:
        sys.path.remove(str(_REPO_ROOT))
    assert callable(module.build_app)
