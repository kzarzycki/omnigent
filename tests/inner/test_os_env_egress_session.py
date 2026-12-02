"""The sys_os_* helper's egress proxy is attributed to its session so it can ask the owner."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import Mock

from omnigent.inner import os_env as os_env_module
from omnigent.inner.os_env import _HelperProcessClient
from omnigent.inner.sandbox import SandboxPolicy


def _policy() -> SandboxPolicy:
    return SandboxPolicy(
        backend_type="none",
        active=False,
        read_roots=[],
        write_roots=[],
        write_files=[],
        allow_network=True,
    )


def _client(tmp_path: Path, session_id: str | None) -> _HelperProcessClient:
    client = _HelperProcessClient(
        cwd=tmp_path,
        shell_path="/bin/sh",
        sandbox=_policy(),
        egress_rules=["GET allowed.example.com/**"],
        egress_session_id=session_id,
    )
    client._tmpdir = tmp_path
    return client


def _start(monkeypatch, client: _HelperProcessClient) -> Mock:
    handle = Mock(relay_port=1234, socket_path=Path("/x.sock"), ca_bundle_path=Path("/ca"))
    handle.auth_token = "t"
    start = Mock(return_value=handle)
    monkeypatch.setattr("omnigent.inner.egress.start_egress_proxy", start)
    client._start_egress_proxy_locked(_policy(), {})
    return start


def test_helper_proxy_is_started_for_its_session(tmp_path, monkeypatch) -> None:
    start = _start(monkeypatch, _client(tmp_path, "conv_1"))
    assert start.call_args.kwargs["session_id"] == "conv_1"


def test_helper_without_a_session_starts_an_unattributed_proxy(tmp_path, monkeypatch) -> None:
    start = _start(monkeypatch, _client(tmp_path, None))
    assert start.call_args.kwargs["session_id"] is None


def test_create_os_environment_carries_the_session(tmp_path) -> None:
    from omnigent.inner.datamodel import OSEnvSpec

    environment = os_env_module.create_os_environment(
        OSEnvSpec(type="caller_process", cwd=str(tmp_path)), egress_session_id="conv_7"
    )
    assert environment is not None
    assert environment._egress_session_id == "conv_7"
    assert environment._helper._egress_session_id == "conv_7"
    environment.close()
