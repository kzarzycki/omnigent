"""The global config is parsed once per version of the file."""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any, cast

import pytest
import yaml

from omnigent.onboarding import provider_config
from omnigent.onboarding.provider_config import load_config


@pytest.fixture()
def config_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An old enough config file for its parse to be reused."""
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
    monkeypatch.setattr(provider_config, "_parsed_config", None)
    path = tmp_path / "config.yaml"
    path.write_text("providers: {one: {kind: key}}\n")
    _age(path)
    return path


def _age(path: Path, seconds: float = 60) -> None:
    """Backdate *path* past the freshness guard; ctime is covered by the patched clock."""
    past = time.time() - seconds
    os.utime(path, (past, past))


@pytest.fixture()
def yaml_parses(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    parses: list[str] = []
    real_load = yaml.safe_load

    def _counting_load(stream: Any) -> Any:
        parses.append("parse")
        return real_load(stream)

    monkeypatch.setattr(yaml, "safe_load", _counting_load)
    return parses


def test_load_config_parses_an_unchanged_file_once(
    config_file: Path, yaml_parses: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every policy-engine build reads the config; only a changed file costs a parse."""
    now = time.time_ns()
    monkeypatch.setattr(provider_config.time, "time_ns", lambda: now + 10_000_000_000)
    # A caller's edits stay its own, whether it got the parse or a reused copy.
    for _ in range(4):
        config = load_config()
        assert config == {"providers": {"one": {"kind": "key"}}}
        cast(dict[str, Any], config["providers"])["injected"] = {}
    assert len(yaml_parses) == 1

    config_file.write_text("providers: {two: {kind: key}}\n")
    assert load_config() == {"providers": {"two": {"kind": "key"}}}
    assert len(yaml_parses) == 2
    config_file.unlink()
    assert load_config() == {}


def test_load_config_does_not_reuse_a_just_written_file(
    config_file: Path, yaml_parses: list[str]
) -> None:
    """A second write in the same timestamp tick would look unchanged, so parse again."""
    config_file.write_text("providers: {new: {kind: key}}\n")
    load_config()
    load_config()
    assert len(yaml_parses) == 2
