"""``omnigent host osudo install`` as a normal user (#2470).

The CLI mints a 0600 temp token file, re-runs itself under ``sudo`` with an absolute
executable path (sudo's ``secure_path`` hides ``~/.local/bin``), and removes the temp
file itself. ``--print-sudo`` keeps the file for the root side's ``--delete-token-file``.
"""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import click
import httpx
import pytest
import yaml
from click.testing import CliRunner

import omnigent.cli as cli_mod
import omnigent.host.osudo.installer as installer_mod
from omnigent.cli import (
    _osudo_executable_argv,
    _osudo_sudo_argv,
    _osudo_sudo_install_args,
    host_osudo_install,
    host_osudo_mint,
)

_ALLOW = "/usr/bin/systemctl *"


@pytest.fixture
def fake_omnigent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    exe = tmp_path / "bin" / "omnigent"
    exe.parent.mkdir()
    exe.write_text("#!/bin/sh\n", encoding="utf-8")
    exe.chmod(0o755)
    monkeypatch.setattr(sys, "argv", [str(exe)])
    monkeypatch.delenv("OMNIGENT_WRAPPER_COMMAND", raising=False)
    return exe


@pytest.fixture
def non_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[str]:
    """Non-root caller; token minting stubbed; returns every temp token path created."""
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.setattr(
        cli_mod,
        "_resolve_token_command_target",
        lambda ctx, server, host_id: ("https://srv.example", "host_1", "box"),
    )
    monkeypatch.setattr("omnigent.chat._remote_headers", lambda *a, **k: {})
    monkeypatch.setattr(
        installer_mod,
        "DEFAULT_OSUDO_PATHS",
        installer_mod.OsudoPaths(config_path=tmp_path / "sudo-gate.yaml"),
    )

    class _Resp:
        status_code = 200

        def json(self) -> dict[str, str]:
            return {"token": "tok_secret"}

    monkeypatch.setattr(httpx, "post", lambda *a, **k: _Resp())
    created: list[str] = []
    real_mkstemp = __import__("tempfile").mkstemp

    def _mkstemp(*args: Any, **kwargs: Any) -> tuple[int, str]:
        kwargs["dir"] = str(tmp_path)
        fd, name = real_mkstemp(*args, **kwargs)
        created.append(name)
        return fd, name

    monkeypatch.setattr("tempfile.mkstemp", _mkstemp)
    return created


def _invoke(*extra: str) -> Any:
    return CliRunner().invoke(
        host_osudo_install,
        ["--user", "alice", "--allow", _ALLOW, *extra],
        obj={},
    )


def test_executable_argv_is_absolute_and_never_bare(
    fake_omnigent: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _osudo_executable_argv() == [str(fake_omnigent.resolve())]

    # argv[0] is a bare name / a non-omnigent script: fall back to PATH lookup.
    monkeypatch.setattr(sys, "argv", ["omnigent"])
    monkeypatch.setattr(
        "shutil.which", lambda name: str(fake_omnigent) if name == "omnigent" else None
    )
    assert _osudo_executable_argv() == [str(fake_omnigent.resolve())]

    # Nothing resolvable: python -m omnigent through the venv's own (unresolved) python.
    monkeypatch.setattr("shutil.which", lambda name: None)
    assert _osudo_executable_argv() == [os.path.abspath(sys.executable), "-m", "omnigent"]


def test_bare_argv0_never_resolves_against_the_working_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hostile = tmp_path / "cwd"
    hostile.mkdir()
    planted = hostile / "omnigent"
    planted.write_text("#!/bin/sh\n", encoding="utf-8")
    planted.chmod(0o755)
    trusted = tmp_path / "bin" / "omnigent"
    trusted.parent.mkdir()
    trusted.write_text("#!/bin/sh\n", encoding="utf-8")
    trusted.chmod(0o755)
    monkeypatch.chdir(hostile)
    monkeypatch.setattr(sys, "argv", ["omnigent"])
    monkeypatch.setattr("shutil.which", lambda name: str(trusted) if name == "omnigent" else None)
    assert _osudo_executable_argv() == [str(trusted.resolve())]


def test_install_args_carry_token_file_and_flags() -> None:
    args = _osudo_sudo_install_args(
        server="https://s",
        host_id="h",
        user="alice",
        allowed_commands=["/a *", "/b"],
        allow_unattributed=True,
        python_executable="/usr/bin/python3",
        ca_bundle="/ca.pem",
        as_json=True,
        token_file="/tmp/tok",
        delete_token_file=True,
    )
    assert args[:3] == ["host", "osudo", "install"]
    assert args.count("--allow") == 2
    for flag in ("--allow-unattributed", "--json", "--delete-token-file"):
        assert flag in args
    assert args[args.index("--token-file") + 1] == "/tmp/tok"
    assert args[args.index("--ca-bundle") + 1] == "/ca.pem"
    bare = _osudo_sudo_install_args(
        server="s",
        host_id="h",
        user="u",
        allowed_commands=["/a"],
        allow_unattributed=False,
        python_executable=None,
        ca_bundle=None,
        as_json=False,
        token_file="/t",
        delete_token_file=False,
    )
    assert "--delete-token-file" not in bare and "--json" not in bare


def test_interactive_runs_sudo_with_absolute_path_and_deletes_token(
    fake_omnigent: Path, non_root: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli_mod, "_stdin_is_interactive", lambda: True)
    calls: list[list[str]] = []
    seen: dict[str, Any] = {}

    def _run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        tmp = cmd[cmd.index("--token-file") + 1]
        seen["mode"] = stat.S_IMODE(os.stat(tmp).st_mode)
        seen["body"] = Path(tmp).read_text(encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(subprocess, "run", _run)
    result = _invoke()
    assert result.exception is None, result.output
    assert len(calls) == 1
    cmd = calls[0]
    assert cmd[:3] == ["sudo", "env", "PYTHONDONTWRITEBYTECODE=1"]
    assert cmd[3] == str(fake_omnigent.resolve())
    assert cmd[4:7] == ["host", "osudo", "install"]
    assert seen == {"mode": 0o600, "body": "tok_secret\n"}
    assert len(non_root) == 1 and not Path(non_root[0]).exists()


@pytest.mark.parametrize("failure", ["exit", "raise", "no_sudo"])
def test_temp_token_file_removed_when_sudo_fails(
    fake_omnigent: Path,
    non_root: list[str],
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    monkeypatch.setattr(cli_mod, "_stdin_is_interactive", lambda: True)

    def _run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if failure == "exit":
            return subprocess.CompletedProcess(cmd, 3)
        if failure == "raise":
            raise KeyboardInterrupt
        raise FileNotFoundError("sudo")

    monkeypatch.setattr(subprocess, "run", _run)
    result = _invoke()
    if failure == "exit":
        assert result.exit_code == 3
    elif failure == "no_sudo":
        assert result.exit_code == 1 and "--print-sudo" in result.output
    else:
        assert result.exit_code == 1  # click maps Ctrl-C to Abort
    assert len(non_root) == 1 and not Path(non_root[0]).exists()


def test_print_sudo_prints_absolute_command_and_keeps_file_for_root(
    fake_omnigent: Path, non_root: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli_mod, "_stdin_is_interactive", lambda: True)
    ran: list[Any] = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: ran.append(a))
    result = _invoke("--print-sudo")
    assert result.exception is None, result.output
    assert not ran
    assert (
        f"sudo env PYTHONDONTWRITEBYTECODE=1 {fake_omnigent.resolve()} host osudo install"
        in result.output
    )
    assert "--delete-token-file" in result.output
    assert f"--token-file {non_root[0]}" in result.output
    assert Path(non_root[0]).exists()  # the root side deletes it


def test_non_interactive_falls_back_to_printing(
    fake_omnigent: Path, non_root: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli_mod, "_stdin_is_interactive", lambda: False)
    ran: list[Any] = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: ran.append(a))
    result = _invoke()
    assert result.exception is None, result.output
    assert not ran and "sudo env PYTHONDONTWRITEBYTECODE=1 /" in result.output
    assert "--delete-token-file" in result.output


def test_print_sudo_python_module_fallback_passes_dash_b(
    non_root: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        cli_mod, "_osudo_executable_argv", lambda: ["/v/bin/python", "-m", "omnigent"]
    )
    result = _invoke("--print-sudo")
    assert result.exception is None, result.output
    assert (
        "sudo env PYTHONDONTWRITEBYTECODE=1 /v/bin/python -B -m omnigent host osudo"
        in result.output
    )


def test_no_sudo_alias_and_wrapper_command_prints(
    fake_omnigent: Path, non_root: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli_mod, "_stdin_is_interactive", lambda: True)
    ran: list[Any] = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: ran.append(a))
    assert _invoke("--no-sudo").exception is None
    monkeypatch.setenv("OMNIGENT_WRAPPER_COMMAND", "mytool omni")
    result = _invoke()
    assert result.exception is None and not ran
    assert "sudo env PYTHONDONTWRITEBYTECODE=1 mytool omni host osudo install" in result.output


def test_root_side_delete_token_file_runs_even_when_install_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(
        cli_mod,
        "_resolve_token_command_target",
        lambda ctx, server, host_id: ("https://srv.example", "host_1", None),
    )

    def _boom(**kwargs: Any) -> None:
        raise click.ClickException("install failed")

    monkeypatch.setattr(cli_mod, "_host_osudo_install_as_root", _boom)
    keep = tmp_path / "keep"
    keep.write_text("tok\n", encoding="utf-8")
    gone = tmp_path / "gone"
    gone.write_text("tok\n", encoding="utf-8")

    r1 = _invoke("--token-file", str(keep))
    assert r1.exception is not None and keep.exists()  # not asked to delete it
    r2 = _invoke("--token-file", str(gone), "--delete-token-file")
    assert r2.exception is not None and not gone.exists()


def test_status_line_goes_to_stderr_so_json_stdout_stays_clean(
    fake_omnigent: Path, non_root: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli_mod, "_stdin_is_interactive", lambda: True)
    monkeypatch.setattr(subprocess, "run", lambda cmd, **k: subprocess.CompletedProcess(cmd, 0))
    result = CliRunner().invoke(
        host_osudo_install,
        ["--user", "alice", "--allow", _ALLOW, "--json"],
        obj={},
    )
    assert result.exit_code == 0, result.output
    assert result.stdout == ""
    assert "Minted osudo token" in result.stderr


@pytest.mark.parametrize("stage", ["write", "executable", "print_args"])
def test_temp_token_file_never_leaks_before_the_command_is_shown(
    fake_omnigent: Path,
    non_root: list[str],
    monkeypatch: pytest.MonkeyPatch,
    stage: str,
) -> None:
    monkeypatch.setattr(cli_mod, "_stdin_is_interactive", lambda: False)
    if stage == "write":
        monkeypatch.setattr(os, "fchmod", lambda *a: (_ for _ in ()).throw(OSError("boom")))
    elif stage == "executable":
        monkeypatch.setattr(
            cli_mod, "_osudo_executable_argv", lambda: (_ for _ in ()).throw(OSError("boom"))
        )
    else:
        monkeypatch.setattr(
            cli_mod, "_osudo_sudo_install_args", lambda **k: (_ for _ in ()).throw(OSError("boom"))
        )
    result = _invoke()
    assert result.exit_code != 0
    assert len(non_root) == 1 and not Path(non_root[0]).exists()


def test_root_side_token_file_deleted_when_target_resolution_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(os, "geteuid", lambda: 0)

    def _no_target(ctx: Any, server: Any, host_id: Any) -> Any:
        raise click.ClickException("no server")

    monkeypatch.setattr(cli_mod, "_resolve_token_command_target", _no_target)
    token = tmp_path / "tok"
    token.write_text("tok\n", encoding="utf-8")
    result = _invoke("--token-file", str(token), "--delete-token-file")
    assert result.exit_code != 0 and not token.exists()


def test_install_args_forward_allow_all() -> None:
    args = _osudo_sudo_install_args(
        server="s",
        host_id="h",
        user="u",
        allowed_commands=[],
        allow_unattributed=False,
        python_executable=None,
        ca_bundle=None,
        as_json=False,
        token_file="/t",
        delete_token_file=False,
        allow_all=True,
    )
    assert "--allow-all" in args and "--allow" not in args


def test_allow_all_and_allow_are_mutually_exclusive(
    fake_omnigent: Path, non_root: list[str]
) -> None:
    result = _invoke("--allow-all")
    assert result.exit_code == 2 and "cannot be combined" in result.output
    assert non_root == []


def test_allow_or_allow_all_is_required(fake_omnigent: Path, non_root: list[str]) -> None:
    result = CliRunner().invoke(host_osudo_install, ["--user", "alice"], obj={})
    assert result.exit_code == 2 and "--allow-all" in result.output
    assert non_root == []


def test_allow_all_prints_sudo_command(
    fake_omnigent: Path, non_root: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli_mod, "_stdin_is_interactive", lambda: False)
    result = CliRunner().invoke(
        host_osudo_install, ["--user", "alice", "--allow-all", "--print-sudo"], obj={}
    )
    assert result.exception is None, result.output
    assert "--allow-all" in result.output and "--allow " not in result.output


def test_root_side_forwards_allow_all_to_install_osudo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(
        cli_mod,
        "_resolve_token_command_target",
        lambda ctx, server, host_id: ("https://srv.example", "host_1", None),
    )

    class _Resp:
        status_code = 200

        def json(self) -> dict[str, Any]:
            return {"keys": [{"kid": "k"}]}

    monkeypatch.setattr(httpx, "get", lambda *a, **k: _Resp())
    captured: dict[str, Any] = {}

    def _install(**kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {"installed": True}

    monkeypatch.setattr("omnigent.host.osudo.installer.install_osudo", _install)
    token = tmp_path / "tok"
    token.write_text("tok\n", encoding="utf-8")
    result = CliRunner().invoke(
        host_osudo_install,
        ["--user", "alice", "--allow-all", "--token-file", str(token), "--json"],
        obj={},
    )
    assert result.exit_code == 0, result.output
    assert captured["allow_all"] is True and captured["allowed_commands"] == []


def test_osudo_sudo_argv_disables_bytecode_for_console_script() -> None:
    argv = _osudo_sudo_argv(["/home/u/.local/bin/omnigent"], ["host", "osudo", "install"])
    assert argv[:3] == ["sudo", "env", "PYTHONDONTWRITEBYTECODE=1"]
    assert argv[3:] == ["/home/u/.local/bin/omnigent", "host", "osudo", "install"]


def test_osudo_sudo_argv_passes_dash_b_for_python_module_fallback() -> None:
    argv = _osudo_sudo_argv(["/venv/bin/python", "-m", "omnigent"], ["x"])
    assert argv == [
        "sudo",
        "env",
        "PYTHONDONTWRITEBYTECODE=1",
        "/venv/bin/python",
        "-B",
        "-m",
        "omnigent",
        "x",
    ]


def test_401_error_includes_secondary_host_mint_guidance_without_tunnel_hint(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.setattr(
        installer_mod,
        "DEFAULT_OSUDO_PATHS",
        installer_mod.OsudoPaths(
            sudoers_path=tmp_path / "sudoers.d" / "omnigent",
            config_path=tmp_path / "sudo-gate.yaml",
        ),
    )
    monkeypatch.setattr(
        cli_mod,
        "_resolve_token_command_target",
        lambda ctx, server, host_id: ("https://srv.example", "host_secondary", "secondary"),
    )
    monkeypatch.setattr("omnigent.chat._remote_headers", lambda *a, **k: {})

    class _Resp401:
        status_code = 401

        def json(self) -> dict[str, str]:
            return {"detail": "Not authenticated"}

    monkeypatch.setattr(httpx, "post", lambda *a, **k: _Resp401())

    for cmd, args in (
        (host_osudo_install, ["--user", "alice", "--allow", _ALLOW]),
        (host_osudo_mint, []),
    ):
        result = CliRunner().invoke(cmd, args, obj={})
        assert result.exit_code != 0
        assert "Server refused osudo token creation (HTTP 401): Not authenticated" in result.output
        assert "omnigent login https://srv.example" in result.output
        assert (
            "omnigent host osudo mint --server https://srv.example --host-id host_secondary "
            "--output osudo.token" in result.output
        )
        assert "--token-file osudo.token" in result.output
        assert "tunnel" not in result.output.lower()
        assert "stale" not in result.output.lower()


def test_host_osudo_mint_stdout_and_json(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        cli_mod,
        "_resolve_token_command_target",
        lambda ctx, server, host_id: ("https://srv.example", host_id or "host_1", None),
    )
    monkeypatch.setattr("omnigent.chat._remote_headers", lambda *a, **k: {})

    class _Resp:
        status_code = 200

        def json(self) -> dict[str, str]:
            return {"host_id": "target_host", "token": "osudo_minted_tok"}

    monkeypatch.setattr(httpx, "post", lambda *a, **k: _Resp())

    res = CliRunner().invoke(host_osudo_mint, ["--host-id", "target_host"], obj={})
    assert res.exit_code == 0, res.output
    assert res.stdout.strip() == "osudo_minted_tok"
    assert "--token-file" in res.stderr

    res_json = CliRunner().invoke(host_osudo_mint, ["--host-id", "target_host", "--json"], obj={})
    assert res_json.exit_code == 0, res_json.output
    assert '"token": "osudo_minted_tok"' in res_json.stdout


def test_host_osudo_mint_writes_0600_output_file_without_echoing_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        cli_mod,
        "_resolve_token_command_target",
        lambda ctx, server, host_id: ("https://srv.example", host_id or "host_1", None),
    )
    monkeypatch.setattr("omnigent.chat._remote_headers", lambda *a, **k: {})

    class _Resp:
        status_code = 200

        def json(self) -> dict[str, str]:
            return {"host_id": "target_host", "token": "osudo_file_secret"}

    monkeypatch.setattr(httpx, "post", lambda *a, **k: _Resp())

    out_file = tmp_path / "nested" / "osudo.token"
    res = CliRunner().invoke(
        host_osudo_mint,
        ["--host-id", "target_host", "--output", str(out_file)],
        obj={},
    )
    assert res.exit_code == 0, res.output
    assert "osudo_file_secret" not in res.output
    assert out_file.read_text(encoding="utf-8") == "osudo_file_secret\n"
    assert stat.S_IMODE(out_file.stat().st_mode) == 0o600
    assert "--token-file osudo.token" in res.output

    out_json = tmp_path / "osudo_json.token"
    res_json = CliRunner().invoke(
        host_osudo_mint,
        ["--host-id", "target_host", "--output", str(out_json), "--json"],
        obj={},
    )
    assert res_json.exit_code == 0, res_json.output
    assert "osudo_file_secret" not in res_json.stdout
    assert '"host_id": "target_host"' in res_json.stdout
    assert out_json.read_text(encoding="utf-8") == "osudo_file_secret\n"
    assert stat.S_IMODE(out_json.stat().st_mode) == 0o600


@pytest.mark.parametrize("given", [None, "7200"], ids=["omitted", "given"])
def test_timeout_reaches_both_the_sudo_command_and_install_osudo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, given: str | None
) -> None:
    monkeypatch.setattr(
        cli_mod,
        "_resolve_token_command_target",
        lambda ctx, server, host_id: ("https://srv.example", "host_1", None),
    )

    class _Resp:
        status_code = 200

        def json(self) -> dict[str, Any]:
            return {"keys": [{"kid": "k"}]}

    monkeypatch.setattr(httpx, "get", lambda *a, **k: _Resp())
    captured: dict[str, Any] = {}
    monkeypatch.setattr(
        "omnigent.host.osudo.installer.install_osudo",
        lambda **kwargs: captured.update(kwargs) or {},
    )
    token = tmp_path / "tok"
    token.write_text("tok\n", encoding="utf-8")
    args = ["--user", "alice", "--allow-all", "--token-file", str(token)]
    if given is not None:
        args += ["--timeout", given]

    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    printed = CliRunner().invoke(host_osudo_install, [*args, "--print-sudo"], obj={})
    assert printed.exit_code == 0, printed.output
    assert ("--timeout 7200.0" in printed.output) is (given is not None)

    monkeypatch.setattr(os, "geteuid", lambda: 0)
    as_root = CliRunner().invoke(host_osudo_install, [*args, "--json"], obj={})
    assert as_root.exit_code == 0, as_root.output
    assert captured["timeout_seconds"] == (None if given is None else 7200.0)


@pytest.mark.parametrize("value", ["0", "-5", "14401"])
def test_timeout_outside_the_range_is_a_usage_error(value: str) -> None:
    result = CliRunner().invoke(
        host_osudo_install, ["--user", "alice", "--allow-all", "--timeout", value], obj={}
    )
    assert result.exit_code == 2
    assert "--timeout" in result.output


def _installed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, username: str = "alice", **overrides: str
) -> Path:
    """Point the installer at a per-user ``sudo-gate.d/<user>.yaml`` holding a token."""
    config = {"server_url": "https://srv.example", "host_id": "host_1", "token": "tok_old"}
    paths = installer_mod.OsudoPaths(
        sudoers_path=tmp_path / "sudoers.d" / "omnigent",
        config_path=tmp_path / "sudo-gate.yaml",
    )
    path = paths.user_config_path(username)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(config | overrides), encoding="utf-8")
    monkeypatch.setattr(installer_mod, "DEFAULT_OSUDO_PATHS", paths)
    return path


def _no_mint(*args: Any, **kwargs: Any) -> Any:
    raise AssertionError("a refresh must not mint a token")


def test_refresh_print_sudo_mints_nothing(
    fake_omnigent: Path, non_root: list[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _installed(monkeypatch, tmp_path)
    monkeypatch.setattr(httpx, "post", _no_mint)

    result = _invoke("--print-sudo")

    assert result.exit_code == 0, result.output
    assert str(fake_omnigent) in result.output
    assert "--token-file" not in result.output and "--delete-token-file" not in result.output
    assert non_root == []


def test_new_token_mints_over_an_existing_install(
    fake_omnigent: Path, non_root: list[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _installed(monkeypatch, tmp_path)

    result = _invoke("--print-sudo", "--new-token")

    assert result.exit_code == 0, result.output
    assert Path(non_root[0]).read_text(encoding="utf-8") == "tok_secret\n"
    assert "--token-file" in result.output


def test_new_token_and_token_file_are_mutually_exclusive(
    fake_omnigent: Path, non_root: list[str], tmp_path: Path
) -> None:
    result = _invoke("--new-token", "--token-file", str(tmp_path / "tok"))

    assert result.exit_code != 0
    assert "--new-token" in result.output


def _root_refresh(
    monkeypatch: pytest.MonkeyPatch, check_status: int
) -> tuple[Any, dict[str, Any], list[dict[str, str]]]:
    """Run the root side with no token file against a stubbed server."""
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(
        cli_mod,
        "_resolve_token_command_target",
        lambda ctx, server, host_id: ("https://srv.example", "host_1", None),
    )
    monkeypatch.setattr(httpx, "post", _no_mint)
    checked: list[dict[str, str]] = []

    def _get(url: str, **kwargs: Any) -> Any:
        if url.endswith("/public-key"):
            return httpx.Response(200, json={"keys": [{"kid": "k"}]})
        checked.append(kwargs["headers"])
        return httpx.Response(check_status)

    monkeypatch.setattr(httpx, "get", _get)
    captured: dict[str, Any] = {}

    def _install(**kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {"installed": True}

    monkeypatch.setattr(installer_mod, "install_osudo", _install)
    return _invoke("--json"), captured, checked


def test_refresh_reuses_the_installed_token(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _installed(monkeypatch, tmp_path)

    result, captured, checked = _root_refresh(monkeypatch, 404)

    assert result.exit_code == 0, result.output
    assert captured["token"] == "tok_old"
    assert checked == [{"X-Omnigent-Osudo-Token": "tok_old", "X-Omnigent-Host-Id": "host_1"}]


@pytest.mark.parametrize(
    ("overrides", "status"),
    [
        ({}, 401),
        ({"server_url": "https://other.example"}, 404),
        ({"host_id": "host_2"}, 404),
        ({"token": ""}, 404),
    ],
)
def test_refresh_refuses_a_token_it_cannot_reuse(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    overrides: dict[str, str],
    status: int,
) -> None:
    path = _installed(monkeypatch, tmp_path, **overrides)
    before = path.read_bytes()

    result, captured, checked = _root_refresh(monkeypatch, status)

    assert result.exit_code != 0
    assert "--new-token" in result.output
    assert captured == {} and path.read_bytes() == before
    if overrides:
        assert checked == [], "a token must not be sent for another server or host"


def test_second_user_install_does_not_reuse_first_user_or_legacy_token(
    fake_omnigent: Path, non_root: list[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _installed(monkeypatch, tmp_path, username="alice")
    # Also place a legacy sudo-gate.yaml on disk.
    legacy = tmp_path / "sudo-gate.yaml"
    legacy.write_text(
        yaml.safe_dump({"server_url": "https://srv.example", "host_id": "host_1", "token": "old"}),
        encoding="utf-8",
    )

    result = CliRunner().invoke(
        host_osudo_install,
        ["--user", "bob", "--allow", _ALLOW, "--print-sudo"],
        obj={},
    )
    assert result.exit_code == 0, result.output
    # Bob has no sudo-gate.d/bob.yaml yet, so a fresh token is minted for bob.
    assert len(non_root) == 1
    assert Path(non_root[0]).read_text(encoding="utf-8") == "tok_secret\n"
    assert "--token-file" in result.output


def test_cli_uninstall_and_status_accept_user_option(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from omnigent.cli import host_osudo_status, host_osudo_uninstall

    captured_uninstall: dict[str, Any] = {}

    def _fake_uninstall(**kwargs: Any) -> dict[str, Any]:
        captured_uninstall.update(kwargs)
        return {"uninstalled": True, "removed": ["/etc/omnigent/sudo-gate.d/bob.yaml"]}

    monkeypatch.setattr(installer_mod, "uninstall_osudo", _fake_uninstall)
    res_un = CliRunner().invoke(host_osudo_uninstall, ["--user", "bob"], obj={})
    assert res_un.exit_code == 0, res_un.output
    assert captured_uninstall["username"] == "bob"

    captured_status: dict[str, Any] = {}

    def _fake_status(**kwargs: Any) -> dict[str, Any]:
        captured_status.update(kwargs)
        return {
            "installed": True,
            "platform": "Linux",
            "files": {},
            "sudoers_valid": True,
            "sudoers_detail": "",
            "allowed_commands": ["/usr/bin/systemctl *"],
            "allow_all": False,
            "config": {
                "host_id": "h1",
                "server_url": "https://srv.example",
                "allowed_uids": [1001],
            },
            "users": {},
        }

    monkeypatch.setattr(installer_mod, "status_osudo", _fake_status)
    res_st = CliRunner().invoke(host_osudo_status, ["--user", "bob", "--json"], obj={})
    assert res_st.exit_code == 0, res_st.output
    assert captured_status["username"] == "bob"

    # As root with no --user, status passes username=None to show all installed users.
    captured_status.clear()
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    res_root = CliRunner().invoke(host_osudo_status, ["--json"], obj={})
    assert res_root.exit_code == 0, res_root.output
    assert captured_status["username"] is None


def test_cli_uninstall_revoke_token_targets_user_config_and_never_invoker_host(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from omnigent.cli import host_osudo_uninstall

    paths = installer_mod.OsudoPaths(
        sudoers_path=tmp_path / "sudoers.d" / "omnigent",
        config_path=tmp_path / "sudo-gate.yaml",
    )
    monkeypatch.setattr(installer_mod, "DEFAULT_OSUDO_PATHS", paths)
    monkeypatch.setattr(
        cli_mod,
        "_resolve_token_command_target",
        lambda ctx, server, host_id: ("https://invoker.example", "HOST_OF_INVOKER", None),
    )
    monkeypatch.setattr("omnigent.chat._remote_headers", lambda *a, **k: {})

    deleted_urls: list[str] = []

    class _Resp:
        status_code = 200

    monkeypatch.setattr(httpx, "delete", lambda url, **k: deleted_urls.append(url) or _Resp())
    monkeypatch.setattr(
        installer_mod, "uninstall_osudo", lambda **kw: {"uninstalled": True, "removed": []}
    )

    # Without bob's config or explicit --server/--host-id, fail closed (never revoke invoker).
    res_missing = CliRunner().invoke(
        host_osudo_uninstall, ["--user", "bob", "--revoke-token"], obj={}
    )
    assert res_missing.exit_code != 0
    assert deleted_urls == []

    # With bob's per-user config present, revoke bob's host_id on bob's server.
    bob_cfg = paths.user_config_path("bob")
    bob_cfg.parent.mkdir(parents=True, exist_ok=True)
    bob_cfg.write_text(
        yaml.safe_dump({"server_url": "https://bob.example", "host_id": "HOST_OF_BOB"}),
        encoding="utf-8",
    )
    res_ok = CliRunner().invoke(host_osudo_uninstall, ["--user", "bob", "--revoke-token"], obj={})
    assert res_ok.exit_code == 0, res_ok.output
    assert deleted_urls == ["https://bob.example/v1/hosts/HOST_OF_BOB/osudo-token"]


def test_bob_install_next_to_alice_unreadable_legacy_without_and_with_new_token(
    fake_omnigent: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from omnigent.server.approval_signing import GrantSigner

    paths = installer_mod.OsudoPaths(
        sudoers_path=tmp_path / "etc" / "sudoers.d" / "omnigent",
        config_path=tmp_path / "etc" / "omnigent" / "sudo-gate.yaml",
        gate_path=tmp_path / "libexec" / "omnigent-sudo-gate",
        runtime_dir=tmp_path / "lib",
        wrapper_path=tmp_path / "bin" / "osudo",
        audit_log_path=tmp_path / "log" / "audit.jsonl",
        consumed_db_path=tmp_path / "state" / "consumed.db",
    )
    signer = GrantSigner()
    installer_mod.install_osudo(
        username="alice",
        allowed_uid=1000,
        allowed_commands=["/usr/bin/systemctl *"],
        server_url="https://srv.example",
        host_id="a" * 32,
        token="tok-alice",
        pinned_public_key=signer.public_jwk(),
        paths=paths,
        require_root=False,
        validate_sudoers=False,
    )
    os.replace(paths.user_sudoers_path("alice"), paths.sudoers_path)
    os.replace(paths.user_config_path("alice"), paths.config_path)
    alice_sudoers_before = paths.sudoers_path.read_bytes()
    alice_cfg_before = paths.config_path.read_bytes()

    monkeypatch.setattr(installer_mod, "DEFAULT_OSUDO_PATHS", paths)
    monkeypatch.setattr(
        cli_mod,
        "_resolve_token_command_target",
        lambda ctx, server, host_id: ("https://srv.example", "b" * 32, None),
    )
    minted_as_uid: list[int] = []
    monkeypatch.setattr(
        cli_mod,
        "_mint_osudo_token_request",
        lambda **kw: minted_as_uid.append(os.geteuid()) or {"token": "tok-bob-fresh"},
    )
    monkeypatch.setattr(cli_mod, "_stdin_is_interactive", lambda: False)

    # 1. Non-root half for bob without --new-token when alice's legacy files are unreadable.
    real_read_text = Path.read_text
    unreadable = {paths.sudoers_path, paths.config_path}

    def _deny_read(self: Path, *args: Any, **kwargs: Any) -> str:
        if self in unreadable:
            raise PermissionError(f"Permission denied: {self}")
        return real_read_text(self, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(os, "geteuid", lambda: 1001)
        mp.setattr(Path, "read_text", _deny_read)
        res_user = CliRunner().invoke(
            host_osudo_install,
            ["--user", "bob", "--allow", "/usr/bin/true", "--print-sudo"],
            obj={},
        )
    assert res_user.exit_code == 0, res_user.output
    assert minted_as_uid == []
    assert "Keeping the installed osudo token" not in res_user.output
    assert "requires root to verify owner" in res_user.output

    # 2. Root half for bob without --new-token / --token-file MUST fail closed and NEVER mint.
    with monkeypatch.context() as mp:
        mp.setattr(os, "geteuid", lambda: 0)
        res_root_fail = CliRunner().invoke(
            host_osudo_install,
            ["--user", "bob", "--allow", "/usr/bin/true"],
            obj={},
        )
    assert res_root_fail.exit_code != 0
    assert "--new-token" in res_root_fail.output
    assert minted_as_uid == []

    # 3. With --new-token, bob mints as non-root and installs without touching alice's legacy.
    with monkeypatch.context() as mp:
        mp.setattr(os, "geteuid", lambda: 1001)
        mp.setattr(Path, "read_text", _deny_read)
        res_bob_mint = CliRunner().invoke(
            host_osudo_install,
            ["--user", "bob", "--allow", "/usr/bin/true", "--new-token", "--print-sudo"],
            obj={},
        )
    assert res_bob_mint.exit_code == 0, res_bob_mint.output
    assert minted_as_uid == [1001]
    assert "--token-file" in res_bob_mint.output
    # Clean up printed temp token file and run root install with it.
    tokens = [tok for tok in res_bob_mint.output.split() if "omnigent-osudo-token-" in tok]
    assert len(tokens) >= 1
    tok_file = Path(tokens[0].strip("'\".,"))
    try:
        assert tok_file.read_text(encoding="utf-8").strip() == "tok-bob-fresh"
        installer_mod.install_osudo(
            username="bob",
            allowed_uid=1001,
            allowed_commands=["/usr/bin/true"],
            server_url="https://srv.example",
            host_id="b" * 32,
            token="tok-bob-fresh",
            pinned_public_key=signer.public_jwk(),
            paths=paths,
            require_root=False,
            validate_sudoers=False,
        )
    finally:
        tok_file.unlink(missing_ok=True)
    assert paths.user_config_path("bob").exists()
    assert paths.sudoers_path.read_bytes() == alice_sudoers_before
    assert paths.config_path.read_bytes() == alice_cfg_before


def test_cli_status_reports_unknown_when_legacy_owner_unreadable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.cli import host_osudo_status

    monkeypatch.setattr(
        installer_mod,
        "status_osudo",
        lambda **kw: {
            "installed": False,
            "legacy_owner_unknown": True,
            "username": "bob",
            "platform": "Linux",
            "files": {},
            "sudoers_valid": None,
            "sudoers_detail": "Run as root (sudo) to inspect /etc/sudoers.d/omnigent",
            "allowed_commands": [],
            "allow_all": False,
            "config": {"readable": False, "note": "Run as root (sudo) to inspect config"},
            "users": {},
        },
    )
    res = CliRunner().invoke(host_osudo_status, ["--user", "bob"], obj={})
    assert res.exit_code == 0, res.output
    assert "Installed: unknown" in res.output
    assert "verify owner for bob" in res.output
