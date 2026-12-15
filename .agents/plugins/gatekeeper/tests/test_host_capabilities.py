"""gatekeeper.py: what a host offers comes from Omnigent's generic host rows when running with it, else from the
`host:` map of ~/.agents/loop.local.yml; `land.needs` fails closed where neither offers a need (#4040)."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from approvals_harness import approvals

ROOT = Path(__file__).resolve().parents[2]
GATEKEEPER = ROOT / "gatekeeper" / "skills" / "gatekeeper" / "scripts" / "gatekeeper.py"
AGENT = ROOT / "omnigent" / "skills" / "omnigent-agents" / "scripts" / "omnigent_agent.py"
MACHINE = "~/.agents/loop.local.yml"
ROWS = [
    {"name": "mac-1", "status": "online", "capabilities": ["env:loop-work"], "placement": "auto"},
    {"name": "worker-1", "status": "online", "capabilities": ["os:linux", "env:loop-work"]},
    {"name": "off-1", "status": "offline", "capabilities": ["env:loop-work"]},
    {
        "name": "keep-1",
        "status": "online",
        "capabilities": ["env:loop-work"],
        "placement": "manual",
    },
    {"name": "lead-1", "status": "online", "capabilities": ["orchestration", "env:loop-work"]},
]


@pytest.fixture(autouse=True)
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A home of the test's own, as host `mac-1` on Linux, standalone (no Omnigent), outside a cloud session."""
    found = tmp_path / "home"
    found.mkdir()
    monkeypatch.setenv("HOME", str(found))
    monkeypatch.setenv(approvals.HOST_NAME_VAR, "mac-1")
    for var in (approvals.HOSTS_JSON_VAR, approvals.OMNIGENT_SERVER_VAR, approvals.CLOUD_KIND_VAR):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(approvals, "in_cloud", lambda: False)
    monkeypatch.setattr(approvals, "platform_tag", lambda: "os:linux")
    monkeypatch.setattr(approvals, "host_said", set())
    return found


def machine(home: Path, text: str) -> Path:
    """~/.agents/loop.local.yml holding `text`."""
    path = home / ".agents" / "loop.local.yml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def rows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, found: list[dict[str, Any]]) -> Path:
    """Omnigent's host rows supplied through LOOP_HOSTS_JSON."""
    path = tmp_path / "hosts.json"
    path.write_text(json.dumps({"hosts": found}))
    monkeypatch.setenv(approvals.HOSTS_JSON_VAR, str(path))
    return path


def policy(needs: str | None = None, extra: str = "") -> str:
    land = f"land:\n  needs: [{needs}]\n" if needs is not None else ""
    return f"{land}{extra}practice:\n  spec: to-spec\n"


def lands(needs: str) -> None:
    with approvals.placed(policy(needs)):
        pass


def refusal(needs: str) -> str:
    with pytest.raises(approvals.Refused) as refused:
        lands(needs)
    return str(refused.value)


# --- standalone: ~/.agents/loop.local.yml's host: ---


def test_standalone_host_capabilities_satisfy_land_needs(home: Path) -> None:
    machine(home, "agents: {}\nhost:\n  capabilities: [env:loop-work, tool:xcode]\n")
    lands("env:loop-work, tool:xcode")
    lands("os:linux, net:forge-direct")  # the platform's tag and the host default stay


def test_standalone_host_lacking_a_capability_fails_closed_naming_it_the_host_and_the_file(
    home: Path,
) -> None:
    machine(home, "host:\n  capabilities: [tool:xcode]\n")
    assert refusal("env:loop-work") == (
        "land needs env:loop-work: host mac-1 lacks env:loop-work"
        f" ({MACHINE} host.capabilities); matching environments: claude-cloud"
    )
    assert refusal("device:phone").endswith("matching environments: none configured")


def test_a_host_with_no_file_fails_closed_naming_the_file(home: Path) -> None:
    assert refusal("env:loop-work") == (
        "land needs env:loop-work: host mac-1 lacks env:loop-work"
        f" (runtime defaults; no host.capabilities in {MACHINE}); matching environments: claude-cloud"
    )
    lands("net:forge-direct")  # a host offers it by default


def test_the_host_name_is_loop_host_name_else_host_name_else_the_hostname(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    machine(home, "host:\n  name: build-7\n")
    assert "host mac-1 lacks" in refusal("tool:xcode")
    monkeypatch.delenv(approvals.HOST_NAME_VAR)
    assert "host build-7 lacks" in refusal("tool:xcode")
    machine(home, "host: {}\n")
    monkeypatch.setattr(approvals.socket, "gethostname", lambda: "box.example.org")
    assert "host box lacks" in refusal("tool:xcode")


def test_no_needs_reads_no_host_file(home: Path) -> None:
    machine(home, "host: [broken]\n")
    with approvals.placed(policy()):
        pass


@pytest.mark.parametrize("tag", ["orchestration", "gpu", "a.b_c-d", "os:macos", "tool:Xcode_15.2"])
def test_plain_and_namespaced_capabilities_are_accepted(tag: str) -> None:
    assert approvals.parse_tags([tag], "here") == [tag]
    assert approvals.settings(policy(tag))["land"]["needs"] == [tag]


@pytest.mark.parametrize(
    "tag", ["Env:loop-work", ":x", "env:", "env:a b", "1env:x", "env:a/b", "a:b:c", "-a", ""]
)
def test_a_malformed_capability_is_refused_naming_both_forms(tag: str) -> None:
    with pytest.raises(approvals.Refused) as refused:
        approvals.settings(policy(f"'{tag}'"))
    said = str(refused.value)
    assert repr(tag) in said and "`<namespace>:<name>`" in said and "plain name" in said


def test_a_plain_orchestration_capability_in_the_host_file_is_read(home: Path) -> None:
    machine(home, "host:\n  capabilities: [orchestration, env:loop-work]\n")
    lands("orchestration")
    assert approvals.machine_host()["capabilities"] == ["orchestration", "env:loop-work"]


# --- an invalid ~/.agents/loop.local.yml ---


@pytest.mark.parametrize(
    "text",
    [
        "host: [a]\n",
        "host:\n  capabilities: os:linux\n",
        "host:\n  capabilities: [Bad]\n",
        "host:\n  capabilities: [3]\n",
        "host:\n  placement: sometimes\n",
        "host:\n  max_load: 0\n",
        "host:\n  max_load: -1\n",
        "host:\n  max_load: true\n",
        "host:\n  max_load: '4'\n",
        "host:\n  min_available_mb: 0\n",
        "host:\n  max_swap_used_mb: -1\n",
        "host:\n  load_wait_seconds: -0.5\n",
        "host:\n  heavy_wrapper: ''\n",
        "host:\n  name: ''\n",
        "host:\n  name: 7\n",
        "host:\n  max_load_1m: 4\n",
        "host:\n  offers: [env:loop-work]\n",
        "host: {a: 1\n",
        "- a list\n",
        "host:\n  name: a\n  name: b\n",
    ],
)
def test_an_invalid_host_file_is_refused_naming_the_file(home: Path, text: str) -> None:
    path = machine(home, text)
    with pytest.raises(approvals.Refused) as refused:
        approvals.machine_host()
    assert str(path) in str(refused.value)
    assert str(path) in refusal("env:loop-work")  # a land that needs something fails closed on it


def test_an_unreadable_host_file_is_refused_naming_the_file(home: Path) -> None:
    path = home / ".agents" / "loop.local.yml"
    path.mkdir(parents=True)
    with pytest.raises(approvals.Refused, match="can't be read") as refused:
        approvals.machine_host()
    assert str(path) in str(refused.value)


@pytest.mark.parametrize(
    ("text", "found"),
    [
        ("", {}),
        ("agents: {}\n", {}),
        ("host:\n", {}),
        (
            "host:\n  max_swap_used_mb: 0\n  load_wait_seconds: 0\n  placement: manual\n",
            {"max_swap_used_mb": 0, "load_wait_seconds": 0, "placement": "manual"},
        ),
    ],
)
def test_an_absent_host_map_reads_empty_and_zero_is_allowed_where_it_means_something(
    home: Path, text: str, found: dict[str, Any]
) -> None:
    machine(home, text)
    assert approvals.machine_host() == found


# --- with Omnigent: generic host rows ---


def test_omnigent_rows_supply_the_hosts_and_exclude_offline_manual_and_orchestration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows(tmp_path, monkeypatch, ROWS)
    found = approvals.matching(approvals.fleet({}, approvals.host_rows()), ["env:loop-work"])
    assert [e.name for e in found] == ["mac-1", "worker-1", "claude-cloud"]


def test_this_hosts_row_lacking_a_need_fails_closed_naming_omnigent(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # the local file's capabilities don't count where Omnigent has this host's row
    machine(home, "host:\n  capabilities: [tool:xcode]\n")
    rows(tmp_path, monkeypatch, [{**ROWS[0], "capabilities": []}, *ROWS[1:]])
    assert refusal("tool:xcode") == (
        "land needs tool:xcode: host mac-1 lacks tool:xcode (Omnigent /v1/hosts);"
        " matching environments: none configured"
    )
    assert refusal("env:loop-work").endswith(
        "(Omnigent /v1/hosts); matching environments: worker-1, claude-cloud"
    )
    lands("os:linux")  # this host's row gains its own platform tag


def test_an_explicit_host_need_lands_on_this_hosts_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows(tmp_path, monkeypatch, ROWS)
    lands("env:loop-work")
    monkeypatch.setenv(approvals.HOST_NAME_VAR, "keep-1")  # a manual host runs what it is asked to
    lands("env:loop-work")


def test_a_host_omnigent_does_not_list_falls_back_to_its_local_file(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    machine(home, "host:\n  capabilities: [tool:xcode]\n")
    rows(tmp_path, monkeypatch, ROWS[1:])
    lands("tool:xcode")
    assert f"({MACHINE} host.capabilities)" in refusal("device:phone")


def test_host_rows_that_cannot_be_read_fail_closed_naming_where(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "hosts.json"
    monkeypatch.setenv(approvals.HOSTS_JSON_VAR, str(path))
    assert f"{approvals.HOSTS_JSON_VAR}={path}: the host rows can't be read" in refusal("os:linux")
    path.write_text(json.dumps({"hosts": [{"name": "a", "capabilities": ["Bad"]}]}))
    assert "'Bad' is no capability" in refusal("os:linux")
    path.write_text(json.dumps({"hosts": [{"name": "a", "placement": "never"}]}))
    assert "placement is 'never'" in refusal("os:linux")


FAKE_AGENT = """\
import json, os, sys
args = sys.argv[1:]
if os.environ.get("WANT_SERVER") is not None:
    want = os.environ["WANT_SERVER"]
    assert args[:2] == (["--server", want] if want else args[:2]) and (want or "--server" not in args), args
    args = args[2:] if want else args
assert args == ["hosts", "--json"], sys.argv
if os.environ.get("HOSTS_DOWN"):
    print("omnigent: the server can't be reached", file=sys.stderr)
    sys.exit(1)
print(json.dumps({"hosts": json.loads(os.environ["HOSTS"])}))
"""


@pytest.fixture
def agent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A stand-in for omnigent_agent.py whose `hosts --json` prints $HOSTS, or fails under $HOSTS_DOWN."""
    script = tmp_path / "omnigent_agent.py"
    script.write_text(FAKE_AGENT)
    monkeypatch.setattr(approvals, "agent_script", lambda: script)
    monkeypatch.setenv("HOSTS", json.dumps(ROWS))
    monkeypatch.delenv("HOSTS_DOWN", raising=False)
    return script


def test_running_with_omnigent_asks_omnigent_agent_hosts(
    agent: Path, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert approvals.host_rows() is None  # standalone: nothing names a server
    monkeypatch.setenv(approvals.OMNIGENT_SERVER_VAR, "http://127.0.0.1:1")
    monkeypatch.setenv("WANT_SERVER", "http://127.0.0.1:1")  # the server goes on as --server
    assert [row["name"] for row in approvals.host_rows() or []] == [r["name"] for r in ROWS]
    monkeypatch.delenv(approvals.OMNIGENT_SERVER_VAR)
    monkeypatch.setenv(
        "WANT_SERVER", ""
    )  # config.yaml alone: no --server, the script's own default
    (home / ".omnigent").mkdir()
    (home / ".omnigent" / "config.yaml").write_text("server: http://127.0.0.1:1\n")
    assert approvals.host_rows() is not None
    monkeypatch.setenv("HOSTS_DOWN", "1")
    assert refusal("os:linux") == (
        "Omnigent /v1/hosts can't be read: omnigent: the server can't be reached"
    )


def test_without_the_omnigent_agents_skill_the_host_runs_standalone(
    agent: Path, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(approvals.OMNIGENT_SERVER_VAR, "http://127.0.0.1:1")
    agent.unlink()
    assert approvals.host_rows() is None


# --- the claude-cloud route ---


def test_a_cloud_session_is_the_claude_cloud_route(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    machine(
        home, "host:\n  capabilities: [net:forge-direct]\n"
    )  # a host's file says nothing of the route
    monkeypatch.setattr(approvals, "in_cloud", lambda: True)
    lands("env:loop-work, os:linux")
    assert refusal("net:forge-direct") == (
        "land needs net:forge-direct: cloud route claude-cloud lacks net:forge-direct"
        " (runtime defaults; a cloud route offers os:linux, env:loop-work); matching environments: none configured"
    )
    monkeypatch.setenv(approvals.CLOUD_KIND_VAR, "other")
    assert "cloud route other lacks" in refusal("net:forge-direct")


# --- match-hosts, through the real CLI ---


def match_hosts(home: Path, *argv: str, env: dict[str, str] | None = None) -> tuple[int, str, str]:
    ran = subprocess.run(
        [sys.executable, str(GATEKEEPER), "match-hosts", "--repo", "owner/repo", *argv],
        capture_output=True,
        text=True,
        cwd=home,
        env={
            **{
                k: v
                for k, v in os.environ.items()
                if k not in (approvals.HOSTS_JSON_VAR, approvals.OMNIGENT_SERVER_VAR)
            },
            "HOME": str(home),
            approvals.HOST_NAME_VAR: "mac-1",
            **(env or {}),
        },
        timeout=60,
        check=False,
    )
    return ran.returncode, ran.stdout, ran.stderr


def test_match_hosts_cli_with_omnigent_rows(home: Path, tmp_path: Path) -> None:
    path = tmp_path / "hosts.json"
    path.write_text(json.dumps({"hosts": ROWS}))
    code, out, _ = match_hosts(
        home, "--json", "--needs", "env:loop-work", env={approvals.HOSTS_JSON_VAR: str(path)}
    )
    assert code == 0
    found = json.loads(out)
    assert (found["repo"], found["needs"]) == ("owner/repo", ["env:loop-work"])
    assert [(m["name"], m["kind"]) for m in found["matches"]] == [
        ("mac-1", "host"),
        ("worker-1", "host"),
        ("claude-cloud", "cloud"),
    ]
    code, out, err = match_hosts(
        home, "--needs", "orchestration", env={approvals.HOSTS_JSON_VAR: str(path)}
    )
    assert (code, out) == (1, "")  # an orchestration host is never matched unasked
    assert err.strip() == "match-hosts: no environment offers orchestration for owner/repo"


def test_match_hosts_cli_standalone_reads_the_host_file(home: Path) -> None:
    machine(home, "host:\n  capabilities: [tool:xcode]\n")
    code, out, _ = match_hosts(home, "--needs", "tool:xcode")
    assert (code, out.split()) == (0, ["mac-1"])
    machine(home, "host:\n  capabilities: [tool:xcode]\n  placement: manual\n")
    assert match_hosts(home, "--needs", "tool:xcode")[0] == 1
    path = machine(home, "host:\n  capabilities: [Bad]\n")
    code, out, err = match_hosts(home, "--needs", "tool:xcode")
    assert (code, out) == (1, "") and str(path) in err


# --- the orchestration host, the heavy wrapper and admission ---


def test_is_orchestration_host_reads_the_host_file_then_supplied_rows(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert not approvals.is_orchestration_host()
    machine(home, "host:\n  capabilities: [orchestration]\n")
    assert approvals.orchestration_source() == f"{MACHINE} host.capabilities"
    machine(home, "host: {}\n")
    rows(
        tmp_path,
        monkeypatch,
        [{"name": "mac-1", "status": "online", "capabilities": ["orchestration"]}],
    )
    assert approvals.orchestration_source() == "Omnigent /v1/hosts"
    monkeypatch.delenv(approvals.HOSTS_JSON_VAR)
    path = machine(home, "host:\n  capabilities: orchestration\n")
    assert not approvals.is_orchestration_host()  # a broken file marks nothing, said once
    assert not approvals.is_orchestration_host()
    assert capsys.readouterr().err.count(str(path)) == 1


def test_heavy_check_refuses_on_an_orchestration_host_naming_the_file(home: Path) -> None:
    machine(home, "host:\n  capabilities: [orchestration]\n")
    env = {**os.environ, "HOME": str(home), "XDG_CACHE_HOME": str(home / "cache")}
    ran = subprocess.run(
        [sys.executable, str(GATEKEEPER), "heavy", "--check"],
        capture_output=True,
        text=True,
        cwd=home,
        env=env,
        timeout=60,
        check=False,
    )
    assert ran.returncode == approvals.DEFAULT_MACHINE_EXIT
    assert (
        f"heavy: refused on orchestration host ({MACHINE} host.capabilities: capability `orchestration`)"
        in ran.stderr
    )


def test_heavy_prefix_reads_the_host_heavy_wrapper(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv(approvals.HEAVY_WRAPPED, raising=False)
    monkeypatch.setattr(approvals, "heavy_probed", {})
    script = tmp_path / "wrap"
    script.write_text('#!/bin/sh\nwhile [ "${1#-}" != "$1" ]; do shift; done\nexec "$@"\n')
    script.chmod(0o755)
    assert approvals.heavy_argv(["true"]) == ["true"]
    machine(home, f"host:\n  heavy_wrapper: {script} --p='A B'\n")
    assert approvals.heavy_argv(["true"]) == [str(script), "--p=A B", "true"]
    path = machine(home, f"host:\n  heavy_wrapper: {script}\n  max_load_1m: 4\n")
    assert approvals.heavy_argv(["true"]) == [
        "true"
    ]  # never fails the gate: the broken file reads as absent
    assert str(path) in capsys.readouterr().err


def test_admission_reads_max_load_and_load_wait_seconds_from_the_host_map(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("GATE_SLOTS", "1")
    monkeypatch.delenv(approvals.SLOT_HELD, raising=False)
    monkeypatch.setattr(approvals, "SLOT_POLL_SECONDS", 0.01)
    monkeypatch.setattr(approvals, "host_load", lambda: {"load_1m": 12.0, "swap_used_mb": 0})
    machine(home, "host:\n  max_load: 4\n  load_wait_seconds: 0.05\n")
    with pytest.raises(
        approvals.MachineFault, match=r"gave up after 0.05 s \(waiting on host load"
    ):
        approvals.take_slot()
    machine(home, "host:\n  max_load: 16\n")
    fd, _path = approvals.take_slot()
    assert fd is not None
    os.close(fd)


# --- fix pass 1: host rows are read strictly, and admission takes this host's Omnigent max_load ---


@pytest.mark.parametrize(
    ("field", "value", "said"),
    [
        ("capabilities", 123, "capabilities are no list"),
        ("capabilities", True, "capabilities are no list"),
        ("capabilities", {"os:linux": True}, "capabilities are no list"),
        ("capabilities", "os:linux", "capabilities are no list"),
        ("placement", False, "placement is False"),
        ("placement", "", "placement is ''"),
        ("placement", "Manual", "placement is 'Manual'"),
        ("placement", 0, "placement is 0"),
        ("max_load", 0, "max_load is 0"),
        ("max_load", "8", "max_load is '8'"),
    ],
)
def test_a_host_row_off_its_form_is_refused_never_read_as_a_default(
    home: Path, tmp_path: Path, field: str, value: Any, said: str
) -> None:
    path = tmp_path / "hosts.json"
    path.write_text(json.dumps({"hosts": [{"name": "mac-1", "status": "online", field: value}]}))
    code, out, err = match_hosts(
        home, "--needs", "env:loop-work", env={approvals.HOSTS_JSON_VAR: str(path)}
    )
    assert (code, out) == (1, "")
    assert said in err and "host mac-1" in err and "Traceback" not in err


def test_a_host_row_without_placement_capabilities_or_max_load_reads_as_an_older_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows(tmp_path, monkeypatch, [{"name": "mac-1", "status": "online"}])
    assert approvals.host_rows() == [
        {
            "name": "mac-1",
            "status": "online",
            "capabilities": [],
            "placement": "auto",
            "max_load": None,
        }
    ]


def admitted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, load: float) -> bool:
    """Whether a heavy slot is admitted at 1-minute load `load` within a short wait."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("GATE_SLOTS", "1")
    monkeypatch.delenv(approvals.SLOT_HELD, raising=False)
    monkeypatch.setattr(approvals, "SLOT_POLL_SECONDS", 0.01)
    monkeypatch.setattr(approvals, "DEFAULT_LOAD_WAIT_SECONDS", 0.05)
    monkeypatch.setattr(approvals, "host_load", lambda: {"load_1m": load, "swap_used_mb": 0})
    try:
        fd, _path = approvals.take_slot()
    except approvals.MachineFault:
        return False
    assert fd is not None
    os.close(fd)
    return True


def test_admission_takes_this_hosts_omnigent_max_load_where_the_host_file_sets_none(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows(tmp_path, monkeypatch, [{"name": "mac-1", "status": "online", "max_load": 4}])
    assert not admitted(tmp_path, monkeypatch, 12.0)  # Omnigent's 4 holds
    assert admitted(tmp_path, monkeypatch, 2.0)
    machine(home, "host:\n  max_load: 16\n")  # the host file's own max_load wins
    assert admitted(tmp_path, monkeypatch, 12.0)


def test_admission_on_a_standalone_host_starts_no_omnigent_command(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (home / ".omnigent").mkdir()
    (home / ".omnigent" / "config.yaml").write_text("server: http://127.0.0.1:1\n")
    monkeypatch.setattr(
        approvals, "host_rows", lambda: pytest.fail("a standalone admission read the host rows")
    )
    assert admitted(tmp_path, monkeypatch, 12.0)  # no max_load anywhere: no limit
    monkeypatch.setenv(approvals.OMNIGENT_SERVER_VAR, "http://127.0.0.1:1")
    monkeypatch.setattr(
        approvals, "host_rows", lambda: (_ for _ in ()).throw(approvals.Refused("down"))
    )
    assert admitted(tmp_path, monkeypatch, 12.0)  # rows that can't be read never fail admission


# --- the repo no longer names hosts ---


def test_gate_exclude_hosts_is_refused_with_its_migration(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(approvals.Refused) as refused:
        approvals.settings(policy(None, "loop:\n  gate_exclude_hosts: [node-keep]\n"))
    said = str(refused.value)
    assert "`loop.gate_exclude_hosts` is gone (#4040)" in said
    assert "placement: manual" in said and "orchestration" in said and "loop.local.yml" in said
    assert "gate_exclude_hosts" not in approvals.SCHEMA["loop"]


def test_no_legacy_host_file() -> None:
    """No `key = value` host file, `placement.hosts` or `gate_exclude_hosts` code is left, and the design rules say
    where host metadata lives (#4040). gatekeeper.py names `gate_exclude_hosts` only in the refusal that migrates it."""
    gone = (
        "host_config_strict",
        "placement.hosts",
        "placement_hosts",
        "gate_exclude_hosts",
        "engineering-loop/host",
    )
    for path in (GATEKEEPER, AGENT):
        text = path.read_text()
        if path == GATEKEEPER:
            text = re.sub(r'\n    "gate_exclude_hosts": .*', "", text)  # MOVED_TO_HOSTS's refusal
        assert [word for word in gone if word in text] == [], path
    rules = (ROOT / "AGENTS.md").read_text()
    for phrase in ("loop.local.yml", ".gatekeeper.yml", "placement: manual"):
        assert phrase in rules, phrase
    assert "fail closed" in rules.lower()
    layers = (ROOT / "docs" / "layers.md").read_text()
    assert "loop.local.yml" in layers
    assert [
        w for w in ("gate_exclude_hosts", "placement.hosts", "hosts.table") if w in layers
    ] == []
