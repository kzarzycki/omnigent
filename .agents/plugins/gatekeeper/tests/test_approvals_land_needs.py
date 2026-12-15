"""approvals.py: `land.needs` against what the environment offers (~/.agents/loop.local.yml's `host:` standalone,
Omnigent's host rows with it, #4040), replacing `land.where` (#3133)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from approvals_harness import approvals

REPO = "owner/repo-a"


def policy(needs: str | None = None, extra: str = "") -> str:
    land = f"land:\n  needs: [{needs}]\n" if needs is not None else ""
    return f"{land}{extra}practice:\n  spec: to-spec\n"


@pytest.fixture
def config(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Write this host's ~/.agents/loop.local.yml (the harness's own, approvals.machine_file()) as host `mac-1`."""
    monkeypatch.setenv(approvals.HOST_NAME_VAR, "mac-1")
    monkeypatch.delenv(approvals.CLOUD_KIND_VAR, raising=False)
    monkeypatch.setattr(approvals, "in_cloud", lambda: False)
    # the fleets below name their own platforms, so the host running the tests must not add its own
    monkeypatch.setattr(approvals, "platform_tag", lambda: "os:linux")
    monkeypatch.setattr(approvals, "repo_slug", lambda: REPO)

    def write(text: str | None) -> Path:
        path = approvals.machine_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        if text is not None:
            path.write_text(text)
        return path

    return write


def lands(loop: str) -> None:
    with approvals.placed(loop):
        pass


def test_a_host_offering_what_land_needs_lands(config: Any) -> None:
    config("host:\n  capabilities: [env:loop-work, net:forge-direct]\n")
    lands(policy("env:loop-work"))


def test_a_host_with_no_config_file_fails_closed_for_env_loop_work(config: Any) -> None:
    with pytest.raises(approvals.Refused) as refused:
        lands(policy("env:loop-work"))
    message = str(refused.value)
    assert message.startswith(
        "land needs env:loop-work: host mac-1 lacks env:loop-work (runtime defaults"
    )
    assert "~/.agents/loop.local.yml" in message
    assert message.endswith("matching environments: claude-cloud")


def test_an_empty_capabilities_list_offers_only_the_platform_and_the_host_default(
    config: Any,
) -> None:
    config("host:\n  capabilities: []\n")
    with pytest.raises(approvals.Refused, match="lacks env:loop-work"):
        lands(policy("env:loop-work"))
    lands(policy(f"{approvals.platform_tag()}, net:forge-direct"))


def test_the_proxy_case_lands_on_a_host_and_refuses_in_a_cloud_session(
    config: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    lands(policy("net:forge-direct"))  # a host with no config file offers it
    monkeypatch.setattr(approvals, "in_cloud", lambda: True)
    with pytest.raises(
        approvals.Refused, match="land needs net:forge-direct: cloud route claude-cloud lacks"
    ):
        lands(policy("net:forge-direct"))
    # a host's file never adds to a cloud route's offers
    config("host:\n  capabilities: [net:forge-direct]\n")
    with pytest.raises(approvals.Refused, match="cloud route claude-cloud lacks"):
        lands(policy("net:forge-direct"))


def test_a_cloud_session_offers_loop_work_and_linux_by_default(
    config: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(approvals, "in_cloud", lambda: True)
    lands(policy("env:loop-work"))
    lands(policy("os:linux"))


@pytest.mark.parametrize(
    ("offers", "cloud", "lacks"),
    [
        ("env:loop-work, net:forge-direct", False, None),
        ("os:linux", False, "env:loop-work"),  # a production host
        ("env:loop-work", True, "net:forge-direct"),  # a cloud session
    ],
)
def test_combined_needs_land_only_where_every_tag_is_offered(
    config: Any, monkeypatch: pytest.MonkeyPatch, offers: str, cloud: bool, lacks: str | None
) -> None:
    config(f"host:\n  capabilities: [{offers}]\n")
    monkeypatch.setattr(approvals, "in_cloud", lambda: cloud)
    loop = policy("env:loop-work, net:forge-direct")
    if lacks is None:
        lands(loop)
        return
    with pytest.raises(
        approvals.Refused, match=f"land needs env:loop-work, net:forge-direct: .* lacks {lacks} "
    ):
        lands(loop)


def test_no_needs_matches_every_place_and_reads_no_config(config: Any) -> None:
    path = config(None)
    path.mkdir()  # a config that can't be read: no need, so it is never read
    lands(policy())
    lands(policy(""))


def test_land_where_is_gone_and_points_to_land_needs(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for place in ("host", "cloud", "claude-cloud", "both"):
        with pytest.raises(approvals.Gone, match="`land.where` is gone \\(#3133\\).*`land.needs`"):
            approvals.settings(policy(None, f"land:\n  where: {place}\n"), strict=True)
        # the base's copy, every loop step's read, drops it saying so once per run (#3428)
        monkeypatch.setattr(approvals, "DEPRECATED", set())
        assert "where" not in approvals.settings(policy(None, f"land:\n  where: {place}\n")).get(
            "land", {}
        )
        assert "`land.where` is gone (#3133)" in capsys.readouterr().err
    assert not hasattr(approvals, "LAND_WHERE") and not hasattr(approvals, "PLACES")
    assert "where" not in approvals.SCHEMA["land"]


@pytest.mark.parametrize("tag", ["Env:loop-work", ":x", "env:", "env:a b", "1env:x", "env:a/b"])
def test_a_malformed_tag_in_land_needs_is_refused_naming_it(tag: str) -> None:
    with pytest.raises(
        approvals.Refused, match="no capability tag; write it as `<namespace>:<name>`"
    ) as refused:
        approvals.settings(policy(f"'{tag}'"))
    assert repr(tag) in str(refused.value)


def test_an_unreadable_host_file_is_refused_naming_the_file(config: Any) -> None:
    path = config(None)
    path.mkdir()
    with pytest.raises(approvals.Refused, match="can't be read") as refused:
        lands(policy("env:loop-work"))
    assert str(path) in str(refused.value)


def test_other_readers_of_the_host_file_take_an_unreadable_one_as_absent(config: Any) -> None:
    config(None).mkdir()
    assert approvals.host_settings() == {}


# --- match-hosts ---


ROWS = [
    {
        "name": "mac-1",
        "status": "online",
        "capabilities": ["os:macos", "tool:xcode", "env:loop-work", "net:forge-direct"],
    },
    {"name": "prod-1", "status": "online", "capabilities": ["os:linux", "net:forge-direct"]},
    {
        "name": "worker-1",
        "status": "online",
        "capabilities": ["os:linux", "env:loop-work", "net:forge-direct"],
    },
    {"name": "spare-1", "status": "offline", "capabilities": ["os:linux", "env:loop-work"]},
    {
        "name": "keep-1",
        "status": "online",
        "capabilities": ["os:linux", "env:loop-work"],
        "placement": "manual",
    },
    {
        "name": "lead-1",
        "status": "online",
        "capabilities": ["os:linux", "env:loop-work", "orchestration"],
    },
]


@pytest.fixture
def fleet(config: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Omnigent's host rows (ROWS, through LOOP_HOSTS_JSON), this host `worker-1`."""
    monkeypatch.setenv(approvals.HOST_NAME_VAR, "worker-1")
    path = tmp_path / "hosts.json"
    path.write_text(json.dumps({"hosts": ROWS}))
    monkeypatch.setenv(approvals.HOSTS_JSON_VAR, str(path))


def run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = approvals.main(["match-hosts", *argv])
    out = capsys.readouterr()
    return code, out.out, out.err


def test_match_hosts_lists_matching_hosts_in_row_order_then_cloud_routes(
    fleet: None, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, _ = run(capsys, "--needs", "env:loop-work", "--repo", "owner/other")
    # offline, manual and orchestration hosts are never matched unasked
    assert (code, out.split()) == (0, ["mac-1", "worker-1", "claude-cloud"])
    code, out, _ = run(capsys, "--needs", "net:forge-direct", "--needs", "os:linux")
    assert (code, out.split()) == (0, ["prod-1", "worker-1"])


def test_match_hosts_json(fleet: None, capsys: pytest.CaptureFixture[str]) -> None:
    code, out, _ = run(capsys, "--json", "--needs", "tool:xcode,os:macos", "--repo", "owner/other")
    assert code == 0
    assert json.loads(out) == {
        "repo": "owner/other",
        "needs": ["tool:xcode", "os:macos"],
        "matches": [
            {
                "name": "mac-1",
                "kind": "host",
                "offers": ["os:macos", "tool:xcode", "env:loop-work", "net:forge-direct"],
            }
        ],
    }


def test_match_hosts_reads_the_policys_land_needs_without_explicit_needs(
    fleet: None, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(approvals, "project", lambda **_kw: (None, policy("tool:xcode")))
    code, out, _ = run(capsys, "--repo", "owner/other")
    assert (code, out.split()) == (0, ["mac-1"])
    # explicit needs win over the policy's
    assert run(capsys, "--needs", "os:linux", "--repo", "owner/other")[1].split() == [
        "prod-1",
        "worker-1",
        "claude-cloud",
    ]


def test_match_hosts_with_no_needs_lists_every_automatic_environment(
    fleet: None, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(approvals, "project", lambda **_kw: (None, policy()))
    code, out, _ = run(capsys)
    assert (code, out.split()) == (0, ["mac-1", "prod-1", "worker-1", "claude-cloud"])


def test_match_hosts_exits_1_naming_the_unmet_needs_when_none_matches(
    fleet: None, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = run(capsys, "--needs", "device:phone", "--repo", REPO)
    assert (code, out) == (1, "")
    assert err.strip() == f"match-hosts: no environment offers device:phone for {REPO}"
    code, out, _ = run(capsys, "--json", "--needs", "device:phone")
    assert (code, json.loads(out)["matches"]) == (1, [])


def test_match_hosts_exits_1_for_invalid_tags_and_host_file(
    config: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = run(capsys, "--needs", "Bare")
    assert (code, out) == (1, "") and "'Bare' is no capability tag" in err
    path = config("host:\n  capabilities: [Bare]\n")
    code, out, err = run(capsys, "--needs", "os:linux")
    assert (code, out) == (1, "") and str(path) in err and "'Bare'" in err
    path.unlink()
    path.mkdir()
    code, out, err = run(capsys, "--needs", "os:linux")
    assert (code, out) == (1, "") and "can't be read" in err


def test_match_hosts_takes_the_policys_needs_invalid_as_exit_1(
    config: Any, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(approvals, "project", lambda **_kw: (None, policy("Bare")))
    code, out, err = run(capsys)
    assert (code, out) == (1, "") and "no capability tag" in err
