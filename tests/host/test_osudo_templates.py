"""Command-template grants (#3902): the catalog's allowlists, and their offline verification."""

from __future__ import annotations

import io
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from omnigent.host.osudo import gate as gate_module
from omnigent.host.osudo.constants import EXIT_REFUSED, OSUDO_TEMPLATES_HEADER
from omnigent.host.osudo.gate import HttpBrokerClient, load_config, run_gate
from omnigent.host.osudo.installer import _stage_runtime_package
from omnigent.host.osudo.security import (
    SudoGateSecurityError,
    resolve_command_argv,
    verify_sudo_grant_offline,
)
from omnigent.host.osudo.templates import (
    COMMAND_TEMPLATES,
    CommandTemplate,
    Option,
    match_template,
    requires_one_shot,
)
from omnigent.server.approval_signing import GrantSigner
from tests.host.test_sudo_gate import _StubBrokerClient, _write_gate_config

_HOST = "4" * 32
_NOW = 1_700_000_000
_SHA = "a" * 64
_CWD = "/srv/app"
_SIGNER = GrantSigner()

# Every catalog template, with commands it must cover.
_ALLOWED: dict[str, list[str]] = {
    "docker-ps@1": [
        "docker ps",
        "docker ps -a --no-trunc --format {{.Names}} --filter status=exited",
        "docker ps -aqn5",
        "docker ps -n 5 --last=3 -q -f name=web -l -s",
    ],
    "docker-system-df@1": ["docker system df", "docker system df -v --format=json"],
    "docker-images@1": ["docker images", "docker images -aq --digests --filter dangling=true"],
    "docker-stats@1": ["docker stats --no-stream", "docker stats -a --no-stream --format json"],
    "docker-builder-prune@1": [
        "docker builder prune",
        "docker builder prune -f --filter until=24h",
    ],
    "docker-image-prune@1": [
        "docker image prune --force --filter=until=1h30m",
        "docker image prune -f --filter until=2026-01-02T03:04:05Z",
    ],
    "docker-system-prune@1": [
        "docker system prune -f",
        "docker system prune --filter until=1700000000",
    ],
    "df@1": ["df", "df -hT / /var/lib", "df -B 1M -x tmpfs -t ext4 --output=source,size -P"],
    "du@1": [
        "du -sh /var/log",
        "du -xhd1 /var",
        "du --max-depth=2 -c -k --apparent-size /srv /opt",
        "du -m",
    ],
    "systemctl-status@1": [
        "systemctl status",
        "systemctl status nginx.service user@1000.service -l --no-pager -n 50",
    ],
    "journalctl@1": [
        "journalctl",
        "journalctl -u nginx -n 100 --no-pager -p err..warning -o json",
        "journalctl -b -1 --since -1h --until now --user",
        "journalctl -n -b -rk --lines=all --boot=0",
    ],
}

# Commands each template must refuse, with the reason it gives.
_REFUSED: list[tuple[str, str, str]] = [
    ("docker-ps@1", "docker ps web", "argument 'web'"),
    ("docker-ps@1", "docker -H tcp://192.0.2.1 ps", "subcommand"),
    ("docker-ps@1", "docker rm -f web", "subcommand"),
    ("docker-ps@1", "docker", "subcommand"),
    ("docker-ps@1", "docker ps --config /tmp/x", "'--config' is not allowed"),
    ("docker-ps@1", "docker ps --format", "needs a value"),
    ("docker-ps@1", "docker ps -n x", "value 'x'"),
    ("docker-ps@1", "docker ps -nx", "value 'x'"),
    ("docker-ps@1", "docker ps --format --all", "value '--all'"),
    ("docker-ps@1", "docker ps --format=", "value ''"),
    ("docker-ps@1", "docker ps -a -", "'-' is not allowed"),
    ("docker-ps@1", "docker ps --", "'--' is not allowed"),
    ("docker-system-df@1", "docker system df -a", "'-a' is not allowed"),
    ("docker-system-df@1", "docker system prune", "subcommand"),
    ("docker-images@1", "docker images --tree", "'--tree' is not allowed"),
    ("docker-stats@1", "docker stats", "--no-stream is missing"),
    ("docker-stats@1", "docker stats --format json -a", "--no-stream is missing"),
    ("docker-stats@1", "docker stats --no-stream=false", "takes no value"),
    ("docker-stats@1", "docker stats --no-stream --no-stream=false", "takes no value"),
    *[
        (f"docker-{kind}-prune@1", f"docker {kind} prune {flags}", reason)
        for kind in ("builder", "image", "system")
        for flags, reason in [
            ("-a", "'-a' is forbidden"),
            ("-fa", "'-a' is forbidden"),
            ("--all", "'--all' is forbidden"),
            ("--all=true -f", "'--all' is forbidden"),
            ("--volumes", "'--volumes' is forbidden"),
            ("-f --volumes=true", "'--volumes' is forbidden"),
            ("--filter label=x", "value 'label=x'"),
            ("--filter until=", "value 'until='"),
            ("--filter until=24h,label=x", "value 'until=24h,label=x'"),
            ("web", "argument 'web'"),
        ]
    ],
    ("df@1", "df var", "argument 'var'"),
    ("df@1", "df ./x", "argument './x'"),
    ("df@1", "df --sync", "'--sync' is not allowed"),
    ("df@1", "df --output=../x", "value '../x'"),
    ("df@1", "df --output source", "argument 'source'"),
    ("df@1", "df -B x", "value 'x'"),
    ("du@1", "du -sh var", "argument 'var'"),
    ("du@1", "du -sh ../etc", "argument '../etc'"),
    ("du@1", "du --files0-from=/etc/shadow", "'--files0-from' is forbidden"),
    ("du@1", "du --files0-from /etc/shadow", "'--files0-from' is forbidden"),
    ("du@1", "du --files0=/etc/shadow", "'--files0' is not allowed"),
    ("du@1", "du -X /etc/shadow /var", "'-X' is forbidden"),
    ("du@1", "du -sX/etc/shadow /var", "'-X' is forbidden"),
    ("du@1", "du --exclude-from=/etc/shadow /var", "'--exclude-from' is forbidden"),
    ("systemctl-status@1", "systemctl restart nginx", "subcommand"),
    ("systemctl-status@1", "systemctl status -H root@192.0.2.1", "'-H' is forbidden"),
    ("systemctl-status@1", "systemctl status --host=root@192.0.2.1", "'--host' is forbidden"),
    ("systemctl-status@1", "systemctl status /etc/shadow", "argument '/etc/shadow'"),
    ("systemctl-status@1", "systemctl status ngin*", "argument 'ngin*'"),
    ("journalctl@1", "journalctl --vacuum-size=1M", "'--vacuum-size' is forbidden"),
    ("journalctl@1", "journalctl --vacuum-time=1s", "'--vacuum-time' is forbidden"),
    ("journalctl@1", "journalctl --vacuum-files 1", "'--vacuum-files' is forbidden"),
    ("journalctl@1", "journalctl --rotate", "'--rotate' is forbidden"),
    ("journalctl@1", "journalctl --flush", "'--flush' is forbidden"),
    ("journalctl@1", "journalctl --relinquish-var", "'--relinquish-var' is forbidden"),
    ("journalctl@1", "journalctl --rot", "'--rot' is not allowed"),
    ("journalctl@1", "journalctl --cursor-file=/etc/x", "'--cursor-file' is not allowed"),
    ("journalctl@1", "journalctl -D /tmp/j", "'-D' is not allowed"),
    ("journalctl@1", "journalctl --since --rotate", "value '--rotate'"),
    ("journalctl@1", "journalctl /usr/bin/id", "argument '/usr/bin/id'"),
    ("journalctl@1", "journalctl -o ../x", "value '../x'"),
    # Another template's command, and other programs.
    ("docker-ps@1", "docker images", "subcommand"),
    ("df@1", "du -sh", "not the template's executable"),
]
_INTERPRETER_COMMANDS = [
    "sh -c id",
    "bash -c id",
    "dash -c id",
    "zsh -c id",
    "python3 -c 0",
    "python3.12 -c 0",
    "perl -e 0",
    "ruby -e 0",
    "node -e 0",
    "env docker ps",
    "xargs docker ps",
    "find / -exec id ;",
    "find / -execdir id ;",
    "sudo docker ps",
]


def _argv(command: str) -> list[str]:
    name, *args = command.split()
    return [f"/usr/bin/{name}", *args]


def _token(template_id: Any = "df@1", *, drop: tuple[str, ...] = (), **changes: Any) -> str:
    """A signed template grant; *changes* replace signer arguments or constraint claims."""
    signing: dict[str, Any] = {
        "grant_id": "grant_t",
        "user_id": "alice",
        "action_kind": "sudo",
        "target_pattern": f"template:{template_id}",
        "scope_type": "host",
        "scope_value": _HOST,
        "duration_kind": "until_revoked",
        "created_at": _NOW,
        "expires_at": None,
    }
    constraints = {
        "hid": _HOST,
        "ruid": 0,
        "rgid": 0,
        "cuid": 1000,
        "argv0_sha256": _SHA,
        "template_id": template_id,
        "cwd": _CWD,
    }
    for key, value in changes.items():
        (signing if key in signing else constraints)[key] = value
    for key in drop:
        del constraints[key]
    return _SIGNER.sign_grant_claims(**signing, exec_constraints=constraints)


def _verify(token: str, argv: list[str], **changes: Any) -> dict[str, Any]:
    expected: dict[str, Any] = {
        "public_key": _SIGNER.public_jwk(),
        "pinned_kid": _SIGNER.kid,
        "expected_host_id": _HOST,
        "expected_argv": argv,
        "expected_cwd": _CWD,
        "expected_caller_uid": 1000,
        "expected_session_id": None,
        "expected_argv0_sha256": _SHA,
        "now": _NOW + 1,
        **changes,
    }
    return verify_sudo_grant_offline(token, **expected)


def test_every_catalog_template_has_cases_and_a_unique_id() -> None:
    assert set(_ALLOWED) == set(COMMAND_TEMPLATES)
    assert {template_id for template_id, _, _ in _REFUSED} == set(COMMAND_TEMPLATES)


@pytest.mark.parametrize(
    ("template_id", "command"), [(tid, cmd) for tid, cmds in _ALLOWED.items() for cmd in cmds]
)
def test_template_grant_covers_its_commands_offline(template_id: str, command: str) -> None:
    argv = _argv(command)
    template = match_template(argv)
    assert template is COMMAND_TEMPLATES[template_id]
    assert _verify(_token(template_id), argv)["template_id"] == template_id


@pytest.mark.parametrize(("template_id", "command", "reason"), _REFUSED)
def test_template_grant_refuses_anything_else(template_id: str, command: str, reason: str) -> None:
    with pytest.raises(SudoGateSecurityError, match="outside the granted template") as refused:
        _verify(_token(template_id), _argv(command))
    assert reason in str(refused.value)


@pytest.mark.parametrize(
    ("template_id", "argv"),
    [
        ("docker-ps@1", ["/usr/bin/docker", "ps", "--format", "a\nb"]),
        ("docker-ps@1", ["/usr/bin/docker", "ps", "--format", "\x1b[2J"]),
        ("docker-ps@1", ["/usr/bin/docker", "ps -a"]),
        ("df@1", ["/usr/bin/df", "/var\n"]),
        ("df@1", ["/usr/bin/df", ""]),
        ("systemctl-status@1", ["/usr/bin/systemctl", "status", "nginx\n"]),
        ("df@1", ["/home/agent/bin/df"]),
        ("df@1", ["/opt/homebrew/bin/df"]),
        ("df@1", ["df"]),
    ],
)
def test_control_characters_and_untrusted_directories_are_refused(
    template_id: str, argv: list[str]
) -> None:
    assert match_template(argv) is None
    with pytest.raises(SudoGateSecurityError, match="outside the granted template"):
        _verify(_token(template_id), argv)


@pytest.mark.parametrize("template_id", ["df@2", "docker-run@1", "", None, 1, ["df@1"]])
def test_unknown_template_id_fails_closed(template_id: Any) -> None:
    with pytest.raises(SudoGateSecurityError, match="unknown command template"):
        _verify(_token(template_id), _argv("df"))


def test_unknown_template_id_is_refused_even_beside_a_matching_exact_argv() -> None:
    with pytest.raises(SudoGateSecurityError, match="unknown command template"):
        _verify(_token("df@2", argv=_argv("df")), _argv("df"))


def test_ignore_cwd_is_per_template() -> None:
    assert {tid for tid, t in COMMAND_TEMPLATES.items() if not t.ignore_cwd} == {"du@1"}
    for template_id, commands in _ALLOWED.items():
        token = _token(template_id)
        no_cwd = _token(template_id, drop=("cwd",))
        argv = _argv(commands[0])
        if COMMAND_TEMPLATES[template_id].ignore_cwd:
            _verify(token, argv, expected_cwd="/elsewhere")
            _verify(no_cwd, argv, expected_cwd="/elsewhere")
            continue
        _verify(token, argv)
        for bad in (token, no_cwd):
            with pytest.raises(SudoGateSecurityError, match="cwd does not match"):
                _verify(bad, argv, expected_cwd="/elsewhere")


@pytest.mark.parametrize(
    ("claims", "expected", "reason"),
    [
        ({"argv0_sha256": "b" * 64}, {}, "argv0_sha256"),
        ({"drop": ("argv0_sha256",)}, {}, "argv0_sha256"),
        ({}, {"expected_argv0_sha256": None}, "argv0_sha256"),
        ({"drop": ("argv0_sha256",)}, {"expected_argv0_sha256": None}, "argv0_sha256"),
        ({"hid": "5" * 32}, {}, "host_id"),
        ({"cuid": 1001}, {}, "caller_uid"),
        ({"ruid": 1}, {}, "uid/gid"),
        ({}, {"has_writable_warning": True}, "agent-writable"),
        ({"duration_kind": "1h", "expires_at": _NOW}, {}, "expired"),
        ({"duration_kind": "1h"}, {}, "exp"),
        (
            {"duration_kind": "once", "expires_at": _NOW + 60, "nonce": "n" * 16},
            {"expected_nonce": "n" * 16},
            "lasting",
        ),
        ({"scope_type": "everywhere", "scope_value": None}, {}, "not allowed for sudo"),
        ({"scope_type": "host", "scope_value": "5" * 32}, {}, "does not match this host"),
        (
            {"scope_type": "session", "scope_value": "conv_1"},
            {"expected_session_id": "conv_1", "session_attribution_verified": False},
            "verified session attribution",
        ),
        (
            {"scope_type": "session", "scope_value": "conv_1"},
            {"expected_session_id": "conv_2", "session_attribution_verified": True},
            "attributed session",
        ),
    ],
)
def test_template_grant_keeps_every_other_offline_check(
    claims: dict[str, Any], expected: dict[str, Any], reason: str
) -> None:
    with pytest.raises(SudoGateSecurityError, match=reason):
        _verify(_token(**claims), _argv("df"), **expected)


def test_template_grant_accepts_1h_and_a_verified_session() -> None:
    token = _token(
        duration_kind="1h", expires_at=_NOW + 3600, scope_type="session", scope_value="conv_1"
    )
    _verify(token, _argv("df"), expected_session_id="conv_1", session_attribution_verified=True)


# ── Interpreters and exec wrappers ───────────────────────────────────────────────────────


@pytest.mark.parametrize("command", _INTERPRETER_COMMANDS)
def test_interpreters_and_wrappers_run_only_on_an_exact_one_shot_grant(command: str) -> None:
    argv = _argv(command)
    assert match_template(argv) is None
    for template_id in COMMAND_TEMPLATES:
        with pytest.raises(SudoGateSecurityError, match="outside the granted template"):
            _verify(_token(template_id), argv)

    exact = {"argv": argv, "drop": ("template_id",)}
    with pytest.raises(SudoGateSecurityError, match="interpreter"):
        _verify(_token(**exact), argv)
    once = _token(**exact, duration_kind="once", expires_at=_NOW + 60, nonce="n" * 16)
    assert _verify(once, argv, expected_nonce="n" * 16)["dur"] == "once"


def test_ordinary_commands_keep_exact_lasting_grants() -> None:
    for command in ("systemctl restart nginx", "find /var -name x", "docker run alpine"):
        argv = _argv(command)
        assert not requires_one_shot(argv)
        _verify(_token(argv=argv, drop=("template_id",)), argv)


@pytest.mark.parametrize("name", ["sh", "python3", "env", "xargs", "find", "sudo"])
def test_the_catalog_cannot_hold_an_interpreter_or_wrapper(name: str) -> None:
    with pytest.raises(ValueError, match="never a template"):
        CommandTemplate(
            template_id="x@1",
            label="",
            description="",
            executable=name,
            options={},
            ignore_cwd=True,
        )


def test_the_catalog_cannot_allow_an_option_it_forbids() -> None:
    with pytest.raises(ValueError, match="both allowed and forbidden"):
        CommandTemplate(
            template_id="x@1",
            label="",
            description="",
            executable="df",
            options={"-a": Option()},
            forbidden=frozenset({"-a"}),
            ignore_cwd=True,
        )


def test_optional_value_is_taken_from_the_next_argument_only_when_it_reads_as_one() -> None:
    option = Option(re.compile(r"[0-9]+"), optional=True)
    template = CommandTemplate(
        template_id="x@1",
        label="",
        description="",
        executable="tool",
        options={"-n": option, "-q": Option()},
        argument=re.compile(r"/.*"),
        ignore_cwd=True,
    )
    template.check_argv(["/usr/bin/tool", "-n", "5", "/x"])
    template.check_argv(["/usr/bin/tool", "-n", "-q"])
    template.check_argv(["/usr/bin/tool", "-n"])
    with pytest.raises(ValueError, match="argument 'x'"):
        template.check_argv(["/usr/bin/tool", "-n", "x"])
    with pytest.raises(ValueError, match="value 'q'"):
        template.check_argv(["/usr/bin/tool", "-nq"])


# ── The gate pipeline ────────────────────────────────────────────────────────────────────


def _run_template_gate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    argv: list[str],
    template_id: str,
    *,
    swap_binary: bool = False,
) -> tuple[int, list[tuple[str, list[str], dict[str, str]]], dict[str, Any], str]:
    """Run the gate on a stand-in executable at *argv[0]* with a server that grants a template."""
    fake = tmp_path / "real-binary"
    fake.write_text("#!/bin/sh\n", encoding="utf-8")
    fake.chmod(0o755)
    real_snapshot = gate_module.snapshot_executable
    monkeypatch.setattr(gate_module, "resolve_command_argv", lambda cmd, system=None: list(cmd))
    monkeypatch.setattr(gate_module, "snapshot_executable", lambda _path: real_snapshot(str(fake)))
    monkeypatch.setattr(gate_module, "detect_risk_warnings", lambda *_a, **_k: [])
    signer = GrantSigner()

    def _grant(payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        now = int(gate_module.time.time())
        token = signer.sign_grant_claims(
            grant_id="grant_live",
            user_id="alice",
            action_kind="sudo",
            target_pattern=f"template:{template_id}",
            scope_type="host",
            scope_value=_HOST,
            duration_kind="1h",
            created_at=now,
            expires_at=now + 3600,
            exec_constraints={
                "hid": _HOST,
                "ruid": 0,
                "rgid": 0,
                "cuid": payload["caller_uid"],
                "argv0_sha256": payload["argv0_sha256"],
                "template_id": template_id,
            },
        )
        if swap_binary:
            fake.write_text("#!/bin/sh\necho replaced\n", encoding="utf-8")
        return 200, {"status": "granted", "approved": True, "grant": {"signed_token": token}}

    executed: list[tuple[str, list[str], dict[str, str]]] = []
    err = io.StringIO()
    code = run_gate(
        ["--", *argv],
        config_path=_write_gate_config(tmp_path, signer, host_id=_HOST, allow_unattributed=True),
        env={"SUDO_UID": "1000", "SUDO_GID": "1000", "SUDO_USER": "alice"},
        cwd=str(tmp_path),
        check_root=False,
        broker_client=_StubBrokerClient(signer=signer, host_id=_HOST, submit_handler=_grant),
        exec_fn=lambda path, args, env: executed.append((path, args, env)),
        attribution_fn=lambda _uid: None,
        stderr=err,
    )
    (entry,) = map(json.loads, (tmp_path / "audit.jsonl").read_text().splitlines())
    return code, executed, entry, err.getvalue()


def test_gate_runs_the_exact_argv_and_audits_it_with_the_template(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    argv = ["/usr/bin/journalctl", "-u", "nginx", "-n", "5"]
    code, executed, entry, err = _run_template_gate(tmp_path, monkeypatch, argv, "journalctl@1")
    assert code == 0, err
    ((path, ran, env),) = executed
    assert (path, ran) == (argv[0], argv)
    # On a terminal systemd would page through less, which can start a root shell.
    assert env["SYSTEMD_PAGER"] == "cat"
    assert entry["outcome"] == "exec"
    assert entry["template_id"] == "journalctl@1"
    assert entry["resolved_argv"] == argv
    assert entry["grant_id"] == "grant_live"
    assert (entry["duration"], entry["scope"]) == ("1h", "host")


def test_gate_refuses_a_command_outside_the_template_the_server_granted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    code, executed, entry, err = _run_template_gate(
        tmp_path, monkeypatch, ["/usr/bin/journalctl", "--rotate"], "journalctl@1"
    )
    assert code == EXIT_REFUSED
    assert executed == []
    assert entry["outcome"] == "refused"
    assert "'--rotate' is forbidden" in err


def test_gate_blocks_a_binary_swapped_after_a_template_grant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    code, executed, _entry, err = _run_template_gate(
        tmp_path, monkeypatch, ["/usr/bin/df", "-h"], "df@1", swap_binary=True
    )
    assert code == EXIT_REFUSED
    assert executed == []
    assert "TOCTOU" in err


def test_both_systemd_templates_turn_the_pager_off() -> None:
    paged = {tid for tid, t in COMMAND_TEMPLATES.items() if t.env == {"SYSTEMD_PAGER": "cat"}}
    assert paged == {"systemctl-status@1", "journalctl@1"}


def test_gate_tells_the_server_which_templates_it_can_verify(tmp_path: Path) -> None:
    config = load_config(_write_gate_config(tmp_path, GrantSigner()), check_permissions=False)
    sent = HttpBrokerClient(config)._headers[OSUDO_TEMPLATES_HEADER]
    assert sent.split(",") == list(COMMAND_TEMPLATES)


def test_the_staged_root_runtime_carries_the_catalog(tmp_path: Path) -> None:
    """The gate imports only what the installer copied, so a missing module breaks every osudo."""
    _stage_runtime_package(tmp_path / "rt")
    code = (
        "import sys; sys.path.insert(0, sys.argv[1]);"
        "import omnigent.host.osudo.gate, omnigent.host.osudo.templates as t; print(t.__file__)"
    )
    done = subprocess.run(
        [sys.executable, "-I", "-c", code, str(tmp_path / "rt")], capture_output=True, text=True
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.startswith(str(tmp_path / "rt"))


def test_a_real_resolved_command_matches() -> None:
    resolved = resolve_command_argv(["df", "-h", "/"])
    if Path(resolved[0]).name != "df":
        pytest.skip("this system's df is a multi-call binary, which stays exact-only")
    template = match_template(resolved)
    assert template is not None and template.template_id == "df@1"
