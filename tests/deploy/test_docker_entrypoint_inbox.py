"""The Docker entrypoint wires the Inbox store so ``/v1/inbox/items`` is mounted."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from deploy.docker import entrypoint
from omnigent.planes.routes import iter_effective_routes


def test_build_app_mounts_inbox_items_router(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_url = f"sqlite:///{tmp_path / 'omnigent.db'}"
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("ARTIFACT_DIR", str(tmp_path / "artifacts"))
    monkeypatch.setenv("OMNIGENT_CONFIG", str(tmp_path / "missing.yaml"))
    monkeypatch.setenv("OMNIGENT_AUTH_ENABLED", "0")
    monkeypatch.setenv("OMNIGENT_LOCAL_SINGLE_USER", "1")

    resolved_config = entrypoint._resolve_config()
    entrypoint.run_migrations(resolved_config.database_url)
    built = entrypoint.build_app(resolved_config)

    paths = {route.path for route in iter_effective_routes(built.app.routes)}
    assert any(path.startswith("/v1/inbox/items") for path in paths)

    with TestClient(built.app) as client:
        assert client.get("/v1/info").json().get("inbox_items_available") is True
        assert client.get("/v1/inbox/items").status_code != 404
