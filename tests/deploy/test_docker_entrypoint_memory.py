"""The Docker entrypoint builds its memory store from the config's ``memory:`` block.

The same as ``omnigent server`` does.
"""

from __future__ import annotations

from pathlib import Path

import click
import pytest

from deploy.docker import entrypoint
from omnigent.stores.memory_store.sqlalchemy_store import SqlAlchemyMemoryStore


def _build(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, config: str) -> entrypoint._BuiltApp:
    config_path = tmp_path / "config.yaml"
    config_path.write_text(config)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'omnigent.db'}")
    monkeypatch.setenv("ARTIFACT_DIR", str(tmp_path / "artifacts"))
    monkeypatch.setenv("OMNIGENT_CONFIG", str(config_path))
    monkeypatch.setenv("OMNIGENT_AUTH_ENABLED", "0")
    monkeypatch.setenv("OMNIGENT_LOCAL_SINGLE_USER", "1")
    resolved_config = entrypoint._resolve_config()
    entrypoint.run_migrations(resolved_config.database_url)
    return entrypoint.build_app(resolved_config)


def test_memory_block_is_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(click.ClickException, match="Unknown memory backend 'nope'"):
        _build(tmp_path, monkeypatch, "memory:\n  backend: nope\n")


def test_no_memory_block_keeps_the_database_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import omnigent.cli

    made: list[object] = []
    real = omnigent.cli._create_memory_store

    def spy(*args: object) -> object:
        made.append(real(*args))
        return made[-1]

    monkeypatch.setattr(omnigent.cli, "_create_memory_store", spy)
    _build(tmp_path, monkeypatch, "{}\n")
    assert len(made) == 1 and isinstance(made[0], SqlAlchemyMemoryStore)
