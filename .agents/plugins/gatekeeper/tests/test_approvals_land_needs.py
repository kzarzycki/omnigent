"""approvals.py: `land.needs` against what the environment offers (the host config's offers), replacing `land.where` (#3133)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from approvals_harness import approvals

REPO = "owner/repo-a"


def policy(needs: str | None = None, extra: str = "") -> str:
    land = f"land:\n  needs: [{needs}]\n" if needs is not None else ""
    return f"# Loop facts\n\n## Settings\n\n```yaml\n{land}{extra}practice:\n  spec: to-spec\n```\n"


@pytest.fixture
def config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Write the host config file (XDG_CONFIG_HOME is this test's own) as this host `mac-1`, on a repo's checkout."""
    home = tmp_path / "xdg"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home))
    monkeypatch.setenv(approvals.HOST_NAME_VAR, "mac-1")
    monkeypatch.delenv(approvals.CLOUD_KIND_VAR, raising=False)
    monkeypatch.setattr(approvals, "in_cloud", lambda: False)
    # the worker-1 / mac-1 fleet below names its own platforms, so the host running the tests must not add its own
    monkeypatch.setattr(approvals, "platform_tag", lambda: "os:linux")
    monkeypatch.setattr(approvals, "repo_slug", lambda: REPO)

    def write(text: str | None) -> Path:
        path = Path(approvals.host_config_path())
        path.parent.mkdir(parents=True, exist_ok=True)
        if text is not None:
            path.write_text(text)
        return path

    return write


def lands(loop: str) -> None:
    with approvals.placed(loop):
        pass


def test_a_host_offering_what_land_needs_lands(config: Any) -> None:
    config("offers = env:loop-work, net:forge-direct\n")
    lands(policy("env:loop-work"))
    config(
        "host.mac-1.offers = env:loop-work\n"
    )  # the first line of a key wins: the earlier file stands


def test_a_host_set_by_the_fleet_entry_for_its_name_lands(config: Any) -> None:
    config("host.mac-1.offers = os:macos, env:loop-work # the worker\n")
    lands(policy("env:loop-work"))


def test_a_host_omitting_the_need_refuses_naming_the_tag_the_key_and_matching_environments(
    config: Any,
) -> None:
    path = config(
        "host.mac-1.offers = net:forge-direct\n"
        "host.worker-1.offers = os:linux, env:loop-work\n"
        "cloud.claude-cloud.offers = env:loop-work\n"
    )
    with pytest.raises(approvals.Refused) as refused:
        lands(policy("env:loop-work"))
    assert str(refused.value) == (
        "land needs env:loop-work: host mac-1 lacks env:loop-work"
        f" (host.mac-1.offers in {path}); matching environments: worker-1, claude-cloud"
    )


def test_a_host_with_no_config_file_fails_closed_for_env_loop_work(config: Any) -> None:
    with pytest.raises(approvals.Refused) as refused:
        lands(policy("env:loop-work"))
    message = str(refused.value)
    assert message.startswith(
        "land needs env:loop-work: host mac-1 lacks env:loop-work (runtime defaults"
    )
    assert message.endswith("matching environments: claude-cloud")


def test_a_per_repo_omission_refuses_that_repo_and_not_another(
    config: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = config(f"offers = env:loop-work, net:forge-direct\noffers.{REPO} = net:forge-direct\n")
    with pytest.raises(
        approvals.Refused, match=f"lacks env:loop-work \\(offers.{REPO} in {path}\\)"
    ):
        lands(policy("env:loop-work"))
    monkeypatch.setattr(approvals, "repo_slug", lambda: "owner/other")
    lands(policy("env:loop-work"))


def test_a_fleet_per_repo_omission_refuses_that_repo_and_not_another(
    config: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    config(f"host.mac-1.offers = env:loop-work\nhost.mac-1.offers.{REPO} = net:forge-direct\n")
    with pytest.raises(approvals.Refused, match=f"\\(host.mac-1.offers.{REPO} in "):
        lands(policy("env:loop-work"))
    monkeypatch.setattr(approvals, "repo_slug", lambda: "owner/other")
    lands(policy("env:loop-work"))


def test_a_per_repo_key_outranks_the_others_in_the_documented_order(config: Any) -> None:
    config(
        f"host.mac-1.offers.{REPO} = env:loop-work\n"
        "host.mac-1.offers = net:forge-direct\n"
        "offers = net:forge-direct\n"
    )
    lands(
        policy("env:loop-work")
    )  # offers.<repo> is absent, so host.<host>.offers.<repo> beats offers
    config_path = Path(approvals.host_config_path())
    config_path.write_text(
        f"offers.{REPO} = net:forge-direct\nhost.mac-1.offers.{REPO} = env:loop-work\n"
    )
    with pytest.raises(approvals.Refused, match="lacks env:loop-work"):
        lands(policy("env:loop-work"))


def test_an_empty_offers_value_offers_only_the_platform(config: Any) -> None:
    config("offers =\n")
    with pytest.raises(approvals.Refused, match="lacks net:forge-direct"):
        lands(policy("net:forge-direct"))
    lands(policy(approvals.platform_tag()))


def test_the_proxy_case_lands_on_a_host_and_refuses_in_a_cloud_session(
    config: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    lands(policy("net:forge-direct"))  # a host with no config file offers it
    monkeypatch.setattr(approvals, "in_cloud", lambda: True)
    with pytest.raises(
        approvals.Refused, match="land needs net:forge-direct: cloud route claude-cloud lacks"
    ):
        lands(policy("net:forge-direct"))
    path = config("cloud.claude-cloud.offers = env:loop-work, net:forge-direct\n")
    lands(policy("net:forge-direct"))
    path.write_text("cloud.other.offers = net:forge-direct\n")
    monkeypatch.setenv(approvals.CLOUD_KIND_VAR, "other")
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
        ("net:forge-direct", False, "env:loop-work"),  # a production host
        ("env:loop-work", True, "net:forge-direct"),  # a cloud session
    ],
)
def test_combined_needs_land_only_where_every_tag_is_offered(
    config: Any, monkeypatch: pytest.MonkeyPatch, offers: str, cloud: bool, lacks: str | None
) -> None:
    config(f"offers = {offers}\n")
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


@pytest.mark.parametrize(
    "tag", ["loop-work", "Env:loop-work", ":x", "env:", "env:a b", "1env:x", "env:a/b"]
)
def test_a_malformed_tag_in_land_needs_is_refused_naming_it(tag: str) -> None:
    with pytest.raises(
        approvals.Refused, match="no capability tag; write it as `<namespace>:<name>`"
    ) as refused:
        approvals.settings(policy(f"'{tag}'"))
    assert repr(tag) in str(refused.value)


@pytest.mark.parametrize(
    "line",
    [
        "offers = loop-work",
        "host.w.offers = env:ok, bad",
        "offers.o/r = Env:x",
        "cloud.claude-cloud.offers = nope",
    ],
)
def test_a_malformed_tag_in_an_offers_key_is_refused_naming_the_file_and_key(
    config: Any, line: str
) -> None:
    path = config(f"{line}\n")
    with pytest.raises(approvals.Refused) as refused:
        lands(policy("env:loop-work"))
    assert str(path) in str(refused.value) and line.split(" = ")[0] in str(refused.value)


def test_an_unreadable_host_config_is_refused_naming_the_file(config: Any) -> None:
    path = config(None)
    path.mkdir()
    with pytest.raises(approvals.Refused, match="the host config can't be read") as refused:
        lands(policy("env:loop-work"))
    assert str(path) in str(refused.value)


def test_other_readers_of_the_host_config_still_take_an_unreadable_one_as_absent(
    config: Any,
) -> None:
    config(None).mkdir()
    assert approvals.host_config() == {}


# --- match-hosts ---


FLEET = (
    "host_name = worker-1\n"
    "offers = env:loop-work, net:forge-direct\n"
    "host.mac-1.offers = os:macos, tool:xcode, env:loop-work, net:forge-direct\n"
    "host.mac-1.offers.owner/repo-a = os:macos, tool:xcode, net:forge-direct\n"
    "host.prod-1.offers = os:linux, net:forge-direct\n"
    "cloud.edge.offers = net:forge-direct\n"
)


@pytest.fixture
def fleet(config: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """The FLEET config, whose `host_name` names this host: no `LOOP_HOST_NAME` over it."""
    monkeypatch.delenv(approvals.HOST_NAME_VAR)
    config(FLEET)


def run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = approvals.main(["match-hosts", *argv])
    out = capsys.readouterr()
    return code, out.out, out.err


def test_match_hosts_lists_matching_hosts_in_config_order_then_cloud_routes(
    fleet: None, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    code, out, _ = run(capsys, "--needs", "env:loop-work", "--repo", "owner/other")
    # the local host (host_name) is listed after the fleet's hosts, since only its local `offers` name it
    assert (code, out.split()) == (0, ["mac-1", "worker-1", "claude-cloud"])
    code, out, _ = run(capsys, "--needs", "net:forge-direct", "--needs", "os:linux")
    assert (code, out.split()) == (0, ["prod-1", "worker-1", "edge", "claude-cloud"][:3])


def test_match_hosts_applies_the_per_repo_override(
    fleet: None, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(capsys, "--needs", "env:loop-work", "--repo", REPO)[1].split() == [
        "worker-1",
        "claude-cloud",
    ]
    assert run(capsys, "--needs", "env:loop-work", "--repo", "owner/other")[1].split() == [
        "mac-1",
        "worker-1",
        "claude-cloud",
    ]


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
        "edge",
        "claude-cloud",
    ]


def test_match_hosts_with_no_needs_lists_every_environment(
    fleet: None, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(approvals, "project", lambda **_kw: (None, policy()))
    code, out, _ = run(capsys)
    assert (code, out.split()) == (0, ["mac-1", "prod-1", "worker-1", "edge", "claude-cloud"])


def test_match_hosts_exits_1_naming_the_unmet_needs_when_none_matches(
    fleet: None, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = run(capsys, "--needs", "device:phone", "--repo", REPO)
    assert (code, out) == (1, "")
    assert err.strip() == f"match-hosts: no environment offers device:phone for {REPO}"
    code, out, _ = run(capsys, "--json", "--needs", "device:phone")
    assert (code, json.loads(out)["matches"]) == (1, [])


def test_match_hosts_exits_1_for_invalid_tags_and_host_config(
    config: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = run(capsys, "--needs", "bare")
    assert (code, out) == (1, "") and "'bare' is no capability tag" in err
    config("offers = bare\n")
    code, out, err = run(capsys, "--needs", "os:linux")
    assert (code, out) == (1, "") and "offers" in err and "'bare'" in err
    Path(approvals.host_config_path()).unlink()
    Path(approvals.host_config_path()).mkdir()
    code, out, err = run(capsys, "--needs", "os:linux")
    assert (code, out) == (1, "") and "the host config can't be read" in err


def test_match_hosts_takes_the_policys_needs_invalid_as_exit_1(
    config: Any, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(approvals, "project", lambda **_kw: (None, policy("bare")))
    code, out, err = run(capsys)
    assert (code, out) == (1, "") and "no capability tag" in err
