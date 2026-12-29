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
from click.testing import CliRunner

import omnigent.cli as cli_mod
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
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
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
