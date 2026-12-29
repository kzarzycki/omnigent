"""Bounds of an approval request's wait: the server's default, its env override and the cap."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from omnigent.host.osudo.constants import (
    DEFAULT_REQUEST_TIMEOUT_SECONDS,
    MAX_REQUEST_TIMEOUT_SECONDS,
)
from omnigent.server.approval_broker import (
    APPROVAL_TIMEOUT_ENV_VAR,
    DEFAULT_APPROVAL_TIMEOUT_SECONDS,
    MAX_APPROVAL_TIMEOUT_SECONDS,
    _resolve_default_timeout,
)
from omnigent.server.routes.approvals import ApprovalSubmitRequest, EgressApprovalSubmitRequest

_BODIES = [
    (ApprovalSubmitRequest, {"argv": ["/bin/true"], "cwd": "/"}),
    (EgressApprovalSubmitRequest, {"method": "GET", "host": "a.test", "session_id": "s"}),
]


def test_server_and_gate_agree_on_the_default_and_the_cap() -> None:
    assert DEFAULT_APPROVAL_TIMEOUT_SECONDS == DEFAULT_REQUEST_TIMEOUT_SECONDS == 1800.0
    assert MAX_APPROVAL_TIMEOUT_SECONDS == MAX_REQUEST_TIMEOUT_SECONDS == 14400.0


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, 1800.0),
        ("", 1800.0),
        ("60", 60.0),
        ("14400", 14400.0),
        ("14401", 14400.0),
        ("inf", 14400.0),
        ("0", 1800.0),
        ("-1", 1800.0),
        ("nan", 1800.0),
        ("soon", 1800.0),
    ],
)
def test_env_override_stays_within_range(
    monkeypatch: pytest.MonkeyPatch, raw: str | None, expected: float
) -> None:
    if raw is None:
        monkeypatch.delenv(APPROVAL_TIMEOUT_ENV_VAR, raising=False)
    else:
        monkeypatch.setenv(APPROVAL_TIMEOUT_ENV_VAR, raw)
    assert _resolve_default_timeout() == expected


@pytest.mark.parametrize(("model", "fields"), _BODIES)
def test_request_timeout_is_bounded(
    model: type[ApprovalSubmitRequest | EgressApprovalSubmitRequest], fields: dict[str, str]
) -> None:
    assert model(**fields, timeout_seconds=14400).timeout_seconds == 14400
    for bad in (14401, 0, -1):
        with pytest.raises(ValidationError):
            model(**fields, timeout_seconds=bad)
