"""Turning egress ask-owner on: one feature flag, off by default, needing the approval broker."""

from __future__ import annotations

import httpx
import pytest

from omnigent.inner.egress.ask_owner import (
    BrokerEgressAskOwner,
    egress_ask_owner_for,
    set_egress_ask_owner_provider,
)
from omnigent.runner.app import _configure_egress_ask_owner
from omnigent.runner.identity import RUNNER_SLICE_KEY_ENV_VAR
from omnigent.server.feature_flags import (
    FEATURE_DEFINITIONS,
    FEATURES_ENV_VAR,
    Feature,
    resolve_feature_flags,
)


@pytest.fixture(autouse=True)
def _reset():
    set_egress_ask_owner_provider(None)
    yield
    set_egress_ask_owner_provider(None)


def _factory() -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url="https://omnigent.test")


def test_flag_is_off_by_default_and_documented() -> None:
    definition = next(d for d in FEATURE_DEFINITIONS if d.feature is Feature.EGRESS_ASK_OWNER)
    assert definition.default_enabled is False
    assert definition.frontend_visible is False
    assert "approval_broker" in definition.description
    assert Feature.EGRESS_ASK_OWNER.value == "egress_ask_owner"
    assert not resolve_feature_flags({}).enabled(Feature.EGRESS_ASK_OWNER)


def test_flag_turns_on_by_name_and_off_with_a_dash() -> None:
    on = resolve_feature_flags({FEATURES_ENV_VAR: "approval_broker,egress_ask_owner"})
    assert on.enabled(Feature.EGRESS_ASK_OWNER) and on.enabled(Feature.APPROVAL_BROKER)
    off = resolve_feature_flags({FEATURES_ENV_VAR: "egress_ask_owner,-egress_ask_owner"})
    assert not off.enabled(Feature.EGRESS_ASK_OWNER)


def test_runner_never_asks_with_the_flag_off(monkeypatch) -> None:
    monkeypatch.delenv(FEATURES_ENV_VAR, raising=False)
    _configure_egress_ask_owner(_factory)
    assert egress_ask_owner_for("conv_1") is None


def test_runner_without_a_server_client_factory_never_asks(monkeypatch) -> None:
    monkeypatch.setenv(FEATURES_ENV_VAR, "approval_broker,egress_ask_owner")
    _configure_egress_ask_owner(None)
    assert egress_ask_owner_for("conv_1") is None


def test_runner_with_the_flag_on_asks_for_attributed_sessions(monkeypatch) -> None:
    monkeypatch.setenv(FEATURES_ENV_VAR, "approval_broker,egress_ask_owner")
    monkeypatch.setenv(RUNNER_SLICE_KEY_ENV_VAR, "ab" * 16)
    _configure_egress_ask_owner(_factory)
    asker = egress_ask_owner_for("conv_1")
    assert isinstance(asker, BrokerEgressAskOwner)
    assert asker._session_id == "conv_1"
    assert asker._host_id == "ab" * 16
    assert egress_ask_owner_for(None) is None


def test_turning_the_flag_off_again_clears_the_provider(monkeypatch) -> None:
    monkeypatch.setenv(FEATURES_ENV_VAR, "egress_ask_owner")
    _configure_egress_ask_owner(_factory)
    assert egress_ask_owner_for("conv_1") is not None
    monkeypatch.setenv(FEATURES_ENV_VAR, "")
    _configure_egress_ask_owner(_factory)
    assert egress_ask_owner_for("conv_1") is None
