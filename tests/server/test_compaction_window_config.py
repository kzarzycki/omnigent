"""Server-side compaction-window configuration (env + server config)."""

from __future__ import annotations

import pytest

from omnigent.server import server_config
from omnigent.server.server_config import resolve_compaction_window


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OMNIGENT_AUTOCOMPACT_TOKENS", raising=False)
    monkeypatch.delenv("OMNIGENT_COMPACTION_WINDOW_RATIO", raising=False)
    server_config._cached_compaction_settings.cache_clear()
    yield
    server_config._cached_compaction_settings.cache_clear()


def test_default_is_eighty_percent_of_the_model_window() -> None:
    assert resolve_compaction_window(1_000_000, config={}, environ={}) == 800_000


def test_unknown_window_yields_none() -> None:
    assert resolve_compaction_window(None, config={}, environ={}) is None
    assert resolve_compaction_window(0, config={}, environ={}) is None


def test_ratio_from_server_config_and_env_precedence() -> None:
    cfg = {"compaction_window_ratio": 0.5}
    assert resolve_compaction_window(200_000, config=cfg, environ={}) == 100_000
    env = {"OMNIGENT_COMPACTION_WINDOW_RATIO": "0.9"}
    assert resolve_compaction_window(200_000, config=cfg, environ=env) == 180_000


def test_invalid_ratio_degrades_to_default() -> None:
    env = {"OMNIGENT_COMPACTION_WINDOW_RATIO": "2"}
    assert resolve_compaction_window(100_000, config={}, environ=env) == 80_000


def test_central_autocompact_tokens_cap_overrides_ratio() -> None:
    env = {"OMNIGENT_AUTOCOMPACT_TOKENS": "150000", "OMNIGENT_COMPACTION_WINDOW_RATIO": "0.5"}
    assert resolve_compaction_window(1_000_000, config={}, environ=env) == 150_000
    assert (
        resolve_compaction_window(1_000_000, config={"autocompact_tokens": 120_000}, environ={})
        == 120_000
    )


def test_process_wide_path_reads_env_once(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server_config, "load_server_config", dict)
    monkeypatch.setenv("OMNIGENT_COMPACTION_WINDOW_RATIO", "0.5")
    assert resolve_compaction_window(100_000) == 50_000
    monkeypatch.setenv("OMNIGENT_COMPACTION_WINDOW_RATIO", "0.9")
    assert resolve_compaction_window(100_000) == 50_000  # cached for the process
