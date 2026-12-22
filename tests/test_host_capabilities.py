"""Capability tags of hosts and cloud kinds."""

from __future__ import annotations

from pathlib import Path

import pytest

from omnigent.host.frames import HostHelloFrame, decode_host_frame, encode_host_frame
from omnigent.host_capabilities import (
    HostPlacement,
    detected_os_tag,
    is_capability_tag,
    load_host_agent_wrapper,
    load_host_capability_tags,
    load_host_placement,
    missing_needs,
    normalize_capability_tags,
)


def test_tag_shape() -> None:
    assert is_capability_tag("tool:xcode")
    assert is_capability_tag("device:iphone-15")
    assert not is_capability_tag("Tool:Xcode")
    assert not is_capability_tag("xcode")
    assert not is_capability_tag("tool:")
    assert not is_capability_tag(3)


def test_normalize_drops_malformed_and_dedupes() -> None:
    assert normalize_capability_tags(["b:x", "a:y", "b:x", "bad", 1]) == ["a:y", "b:x"]
    assert normalize_capability_tags("os:linux") == []


def test_missing_needs_is_a_subset_check() -> None:
    assert missing_needs(["os:macos"], ["os:macos", "tool:xcode"]) == []
    assert missing_needs(["tool:xcode", "os:macos"], ["os:linux"]) == ["os:macos", "tool:xcode"]
    assert missing_needs([], None) == []
    assert missing_needs(["os:macos"], None) == ["os:macos"]


def test_host_config_tags_get_the_os_tag(tmp_path: Path) -> None:
    cfg = tmp_path / "config.yaml"
    cfg.write_text("host:\n  capabilities: [tool:xcode, device:iphone-15]\n")

    assert load_host_capability_tags(cfg) == sorted(
        ["tool:xcode", "device:iphone-15", detected_os_tag()]
    )


def test_missing_config_gives_only_the_os_tag(tmp_path: Path) -> None:
    assert load_host_capability_tags(tmp_path / "none.yaml") == [detected_os_tag()]


@pytest.mark.parametrize("value", ["[Xcode]", "tool:xcode", "[3]"])
def test_malformed_config_is_refused(tmp_path: Path, value: str) -> None:
    cfg = tmp_path / "config.yaml"
    cfg.write_text(f"host:\n  capabilities: {value}\n")

    with pytest.raises(ValueError, match=r"host\.capabilities"):
        load_host_capability_tags(cfg)


def test_hello_frame_round_trips_capabilities() -> None:
    hello = HostHelloFrame(
        version="0", frame_protocol_version=1, name="h", host_capabilities=["os:linux"]
    )

    decoded = decode_host_frame(encode_host_frame(hello))

    assert isinstance(decoded, HostHelloFrame)
    assert decoded.host_capabilities == ["os:linux"]
    old = decode_host_frame(
        encode_host_frame(HostHelloFrame(version="0", frame_protocol_version=1, name="h"))
    )
    assert isinstance(old, HostHelloFrame)
    assert old.host_capabilities is None


def test_host_placement_defaults_to_auto_without_a_limit(tmp_path: Path) -> None:
    assert load_host_placement(tmp_path / "none.yaml") == HostPlacement("auto", None, None)
    cfg = tmp_path / "config.yaml"
    cfg.write_text("host:\n  capabilities: [tool:xcode]\n")
    assert load_host_placement(cfg) == HostPlacement("auto", None, None)


def test_host_placement_reads_both_keys(tmp_path: Path) -> None:
    cfg = tmp_path / "config.yaml"
    cfg.write_text("host:\n  placement: manual\n  max_load: 6\n  max_running_sessions: 3\n")
    assert load_host_placement(cfg) == HostPlacement("manual", 6.0, 3)


@pytest.mark.parametrize(
    ("body", "key"),
    [
        ("placement: Manual", "host.placement"),
        ("placement: [auto]", "host.placement"),
        ("max_load: 0", "host.max_load"),
        ("max_load: -2", "host.max_load"),
        ("max_load: true", "host.max_load"),
        ("max_load: high", "host.max_load"),
        ("max_load: .inf", "host.max_load"),
        ("max_running_sessions: 0", "host.max_running_sessions"),
        ("max_running_sessions: -1", "host.max_running_sessions"),
        ("max_running_sessions: 2.5", "host.max_running_sessions"),
        ("max_running_sessions: true", "host.max_running_sessions"),
        ("max_running_sessions: many", "host.max_running_sessions"),
    ],
)
def test_bad_host_placement_is_refused(tmp_path: Path, body: str, key: str) -> None:
    cfg = tmp_path / "config.yaml"
    cfg.write_text(f"host:\n  {body}\n")

    with pytest.raises(ValueError, match=key.replace(".", r"\.")):
        load_host_placement(cfg)


def test_hello_frame_round_trips_placement() -> None:
    hello = HostHelloFrame(
        version="0",
        frame_protocol_version=1,
        name="h",
        placement="manual",
        max_load=6.0,
        max_running_sessions=3,
    )

    decoded = decode_host_frame(encode_host_frame(hello))

    assert isinstance(decoded, HostHelloFrame)
    assert (decoded.placement, decoded.max_load, decoded.max_running_sessions) == (
        "manual",
        6.0,
        3,
    )
    old = decode_host_frame(
        encode_host_frame(HostHelloFrame(version="0", frame_protocol_version=1, name="h"))
    )
    assert isinstance(old, HostHelloFrame)
    assert (old.placement, old.max_load, old.max_running_sessions) == (None, None, None)


@pytest.mark.parametrize("value", [0, -1, 1.5, True, "3"])
def test_hello_frame_rejects_a_bad_max_running_sessions(value: object) -> None:
    import json

    raw = json.loads(
        encode_host_frame(HostHelloFrame(version="0", frame_protocol_version=1, name="h"))
    )
    raw["max_running_sessions"] = value

    with pytest.raises(ValueError, match="max_running_sessions"):
        decode_host_frame(json.dumps(raw))


# --- host.agent_wrapper ---------------------------------------------------------------


def test_agent_wrapper_is_empty_when_unset(tmp_path: Path) -> None:
    assert load_host_agent_wrapper(tmp_path / "none.yaml") == ()
    cfg = tmp_path / "config.yaml"
    cfg.write_text("host:\n  max_load: 4\n")
    assert load_host_agent_wrapper(cfg) == ()
    cfg.write_text("host:\n  agent_wrapper:\n")
    assert load_host_agent_wrapper(cfg) == ()


def test_agent_wrapper_reads_the_command_tokens(tmp_path: Path) -> None:
    cfg = tmp_path / "config.yaml"
    cfg.write_text("host:\n  agent_wrapper: [env, -i]\n")

    assert load_host_agent_wrapper(cfg) == ("env", "-i")


@pytest.mark.parametrize(
    "value",
    ["env", "[]", "[env, '']", "[env, 3]", "['  ']", "{env: 1}", "true"],
)
def test_malformed_agent_wrapper_is_refused(tmp_path: Path, value: str) -> None:
    cfg = tmp_path / "config.yaml"
    cfg.write_text(f"host:\n  agent_wrapper: {value}\n")

    with pytest.raises(ValueError, match=r"host\.agent_wrapper .* non-empty list"):
        load_host_agent_wrapper(cfg)


def test_agent_wrapper_with_a_missing_executable_is_refused(tmp_path: Path) -> None:
    cfg = tmp_path / "config.yaml"
    cfg.write_text("host:\n  agent_wrapper: [no-such-wrapper-binary-xyz, -b]\n")

    with pytest.raises(ValueError, match=r"no-such-wrapper-binary-xyz.*not found on PATH"):
        load_host_agent_wrapper(cfg)
