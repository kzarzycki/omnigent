"""``omnigent host smoke-launch``: real tmux, a fake harness binary, the runner's launch code.

The fake ``claude`` stands in for the installed CLI. Each test runs the smoke in
its child process exactly as the command does, so the runner's
``_auto_create_claude_terminal`` builds the terminal and real tmux runs it.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from click.testing import CliRunner

from omnigent.cli import cli
from omnigent.host import smoke_launch
from omnigent.host.smoke_launch import (
    MIN_PROMPT_BYTES,
    SmokeResult,
    first_error_line,
    run_smoke_launch,
    synthetic_startup_prompt,
)
from omnigent.onboarding import harness_install

pytestmark = pytest.mark.skipif(shutil.which("tmux") is None, reason="requires a real tmux binary")

# Behaviour comes from FAKE_HARNESS_MODE: stay up, exit at once or later, or echo argv then exit.
_FAKE_CLAUDE = """#!{python}
import json, os, pathlib, subprocess, sys, time

args = sys.argv[1:]
if args[:1] == ["--version"]:
    print("9.9.9 (Claude Code)")
    sys.exit(0)
if "-p" in args:  # the runner's model-catalog probe: no answer, exit
    sys.exit(1)
pathlib.Path(os.environ["FAKE_HARNESS_PID_FILE"]).write_text(str(os.getpid()))
pathlib.Path(os.environ["FAKE_HARNESS_ARGV_FILE"]).write_text(json.dumps(args))
mode = os.environ.get("FAKE_HARNESS_MODE", "stay")
if mode == "exit":
    print("fatal: unknown option --bogus", file=sys.stderr)
    sys.exit(2)
if mode == "stay-with-detached-helper":
    # A helper in its own session, as the codex app-server is: killing the group misses it.
    settings = args[args.index("--settings") + 1]
    helper = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(120)", settings], start_new_session=True
    )
    pathlib.Path(os.environ["FAKE_HARNESS_HELPER_PID_FILE"]).write_text(str(helper.pid))
    time.sleep(120)
if mode == "late-exit":
    time.sleep(2)
    print("fatal: lost the model gateway", file=sys.stderr)
    sys.exit(3)
if mode == "echo-argv":
    print(" ".join(args), file=sys.stderr)
    sys.exit(2)
time.sleep(120)
"""


@pytest.fixture(autouse=True)
def smoke_parent(monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Give each test its own work-directory parent, so parallel workers never share one.

    The test fails if a run leaves a work directory in it, whether it passed or timed out.
    """
    parent = Path(tempfile.mkdtemp(prefix="smk-", dir="/tmp"))
    monkeypatch.setattr(smoke_launch, "_short_temp_parent", lambda: str(parent))
    yield parent
    left = list(parent.iterdir())
    shutil.rmtree(parent, ignore_errors=True)
    assert not left, "smoke work directory left behind"


@pytest.fixture
def fake_claude(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Install a fake ``claude`` that the runner's launch code resolves; return its pid file."""
    binary = tmp_path / "bin" / "claude"
    binary.parent.mkdir()
    binary.write_text(_FAKE_CLAUDE.format(python=sys.executable))
    binary.chmod(binary.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{binary.parent}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("OMNIGENT_CLAUDE_PATH", str(binary))
    pid_file = tmp_path / "harness.pid"
    monkeypatch.setenv("FAKE_HARNESS_PID_FILE", str(pid_file))
    monkeypatch.setenv("FAKE_HARNESS_ARGV_FILE", str(tmp_path / "harness.argv"))
    monkeypatch.setenv("FAKE_HARNESS_HELPER_PID_FILE", str(tmp_path / "helper.pid"))
    monkeypatch.setenv("FAKE_HARNESS_MODE", "stay")
    return pid_file


# Under tmux's 16 KB command cap, so these tests do not depend on the launch-script path.
_SMALL_PROMPT_BYTES = 1024


# The fake agy reports its startup rules file, which is how agy receives the prompt.
_FAKE_AGY = """#!{python}
import pathlib, sys, time

args = sys.argv[1:]
if args[:1] == ["--version"]:
    print("99.0.0")
    sys.exit(0)
if args[:1] == ["models"]:
    sys.exit(1)
gemini_dir = pathlib.Path(next(a.split("=", 1)[1] for a in args if a.startswith("--gemini_dir=")))
rules = gemini_dir / "config" / "rules" / "omnigent_instructions.md"
pathlib.Path(sys.argv[0]).with_name("rules.size").write_text(str(len(rules.read_bytes())))
time.sleep(120)
"""


# The fake codex serves the app-server protocol the runner's builder needs (initialize,
# model/list, anything else answered empty) and, as the TUI, connects to its --remote url
# and exits with codex's own error when refused.
_FAKE_CODEX = """#!{python}
import asyncio, json, os, pathlib, sys, time

args = sys.argv[1:]
if args[:1] == ["--version"]:
    print("codex-cli 99.0.0")
    sys.exit(0)
if "app-server" in args:
    import websockets

    port = int(args[args.index("--listen") + 1].rsplit(":", 1)[1])

    async def handle(connection):
        async for raw in connection:
            message = json.loads(raw)
            if "id" in message:
                models = [{{"id": "m", "model": "m", "isDefault": True, "hidden": False}}]
                result = {{"data": models}} if message["method"] == "model/list" else {{}}
                await connection.send(json.dumps({{"id": message["id"], "result": result}}))

    async def serve():
        async with websockets.serve(handle, "127.0.0.1", port):
            await asyncio.Future()

    asyncio.run(serve())
if "--remote" in args:
    from websockets.sync.client import connect

    url = args[args.index("--remote") + 1]
    try:
        connect(url).close()
    except OSError:
        print(f"Error: failed to connect to remote app server at {{url}}: Connection refused",
              file=sys.stderr)
        sys.exit(1)
    pathlib.Path(sys.argv[0]).with_name("tui.connected").write_text("yes")
time.sleep(120)
"""


def _smoke_claude(
    settle_seconds: float = 1.0,
    timeout_seconds: float = 40.0,
    prompt_bytes: int | None = _SMALL_PROMPT_BYTES,
) -> SmokeResult:
    (result,) = run_smoke_launch(
        ["claude-native"],
        settle_seconds=settle_seconds,
        harness_timeout_seconds=timeout_seconds,
        prompt_bytes=prompt_bytes,
    )
    return result


def _is_running(pid: int) -> bool:
    """Whether *pid* is a live process; a zombie awaiting its parent's wait is not."""
    state = subprocess.run(
        ["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, check=False
    ).stdout.strip()
    return bool(state) and not state.startswith("Z")


def _assert_process_gone(pid: int) -> None:
    """The process is gone; a SIGKILLed one may take a moment to disappear."""
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if not _is_running(pid):
            return
        time.sleep(0.05)
    pytest.fail(f"process {pid} is still running")


def _smoke_children_of(parent_pid: int) -> list[int]:
    """Pids of the smoke's per-harness child processes started by *parent_pid*."""
    found = subprocess.run(
        ["pgrep", "-P", str(parent_pid), "-f", "omnigent.host.smoke_launch"],
        capture_output=True,
        text=True,
        check=False,
    )
    return [int(pid) for pid in found.stdout.split()]


def _assert_nothing_left_behind(pid_file: Path, parent: Path) -> None:
    """The smoke child, the fake pane process and the attribution record are gone."""
    assert _smoke_children_of(os.getpid()) == [], "smoke child process still running"
    if pid_file.exists():
        _assert_process_gone(int(pid_file.read_text()))
    roots = Path.home() / ".omnigent" / "daemons" / "terminal-roots.json"
    if roots.exists():
        assert str(parent) not in roots.read_text(), "terminal attribution record left behind"


def test_harness_that_stays_up_is_ok(fake_claude: Path, smoke_parent: Path) -> None:
    result = _smoke_claude()

    assert result == SmokeResult("claude-native", "ok")
    assert fake_claude.exists(), "the fake harness was never launched"
    _assert_nothing_left_behind(fake_claude, smoke_parent)


def test_launch_uses_the_runner_builder_and_config_wrapper(
    fake_claude: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fake receives the flags only the runner's claude launch code composes."""
    config_home = tmp_path / "config-home"
    config_home.mkdir()
    (config_home / "config.yaml").write_text(
        "harness:\n  claude-native:\n    args: ['--smoke-config-flag']\n"
    )
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(config_home))

    result = _smoke_claude()

    assert result.status == "ok", result.line()
    argv = json.loads((tmp_path / "harness.argv").read_text())
    assert "--smoke-config-flag" in argv, "host config's launch args did not reach the launch"
    for runner_flag in ("--mcp-config", "--settings", "--append-system-prompt"):
        assert runner_flag in argv, f"{runner_flag} missing: not the runner's launch code"


def test_harness_that_exits_at_once_fails_with_its_first_error_line(
    fake_claude: Path, smoke_parent: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_HARNESS_MODE", "exit")

    result = _smoke_claude(settle_seconds=10.0)

    assert result == SmokeResult("claude-native", "failed", "fatal: unknown option --bogus")
    _assert_nothing_left_behind(fake_claude, smoke_parent)


def test_harness_that_dies_during_the_settle_window_fails_with_its_error(
    fake_claude: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_HARNESS_MODE", "late-exit")

    result = _smoke_claude(settle_seconds=10.0)

    assert result == SmokeResult("claude-native", "failed", "fatal: lost the model gateway")


def test_error_line_echoing_the_prompt_is_withheld(
    fake_claude: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_HARNESS_MODE", "echo-argv")

    result = _smoke_claude(settle_seconds=10.0)

    assert result.status == "failed"
    assert result.detail == "<line withheld>"
    assert "OMNIGENT-SMOKE-PROMPT" not in result.line()


def test_missing_binary_is_skipped_not_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(harness_install, "missing_harness_cli", lambda harness: object())

    (result,) = run_smoke_launch(["claude-native"])

    assert result == SmokeResult("claude-native", "skipped", "not installed")
    assert not result.failed


def test_launch_that_outlasts_the_timeout_fails_and_is_cleaned_up(
    fake_claude: Path, smoke_parent: Path
) -> None:
    """A harness still settling at the deadline is killed, with its tmux server and files."""
    started = time.monotonic()

    result = _smoke_claude(settle_seconds=60.0, timeout_seconds=8.0)

    assert result == SmokeResult("claude-native", "failed", "timed out after 8s")
    assert time.monotonic() - started < 20
    _assert_nothing_left_behind(fake_claude, smoke_parent)


def test_helper_process_outside_the_childs_group_is_killed(
    fake_claude: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_HARNESS_MODE", "stay-with-detached-helper")

    result = _smoke_claude(settle_seconds=2.0)

    assert result.status == "ok", result.line()
    _assert_process_gone(int((tmp_path / "helper.pid").read_text()))


def test_antigravity_gets_the_over_cap_prompt_through_its_rules_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """agy takes startup text as a rules file, not argv, so the 64 KB prompt passes (no #3104)."""
    binary = tmp_path / "agybin" / "agy"
    binary.parent.mkdir()
    binary.write_text(_FAKE_AGY.format(python=sys.executable))
    binary.chmod(binary.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{binary.parent}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("OMNIGENT_AGY_PATH", str(binary))

    (result,) = run_smoke_launch(["antigravity-native"], settle_seconds=1.0)

    assert result == SmokeResult("antigravity-native", "ok")
    assert int((binary.parent / "rules.size").read_text()) >= MIN_PROMPT_BYTES


def test_codex_pane_reaches_the_app_server_the_runner_started(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The runner keeps codex's app-server up for the pane; the smoke must not stop it first."""
    binary = tmp_path / "codexbin" / "codex"
    binary.parent.mkdir()
    binary.write_text(_FAKE_CODEX.format(python=sys.executable))
    binary.chmod(binary.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{binary.parent}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("OMNIGENT_CODEX_PATH", str(binary))

    (result,) = run_smoke_launch(["codex-native"], settle_seconds=2.0, prompt_bytes=1024)

    assert result == SmokeResult("codex-native", "ok")
    assert (binary.parent / "tui.connected").read_text() == "yes"
    assert _app_servers_running(binary) == [], "codex app-server left running"


def _app_servers_running(binary: Path) -> list[str]:
    listing = subprocess.run(
        ["ps", "-axww", "-o", "pid=,command="], capture_output=True, text=True, check=False
    ).stdout
    return [
        line
        for line in listing.splitlines()
        if f"{binary} app-server" in line and "pytest" not in line
    ]


def test_command_prints_one_line_per_harness_and_exits_1_on_failure(
    fake_claude: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_HARNESS_MODE", "exit")
    monkeypatch.setattr("omnigent.host.smoke_launch.MIN_PROMPT_BYTES", _SMALL_PROMPT_BYTES)
    monkeypatch.setattr(
        harness_install,
        "missing_harness_cli",
        lambda harness: None if harness == "claude-native" else object(),
    )

    outcome = CliRunner().invoke(cli, ["host", "smoke-launch"])

    assert outcome.exit_code == 1
    assert outcome.output.splitlines() == [
        "claude-native: failed: fatal: unknown option --bogus",
        "codex-native: skipped: not installed",
        "antigravity-native: skipped: not installed",
    ]


def test_command_exits_0_when_every_harness_is_ok_or_skipped(
    fake_claude: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        harness_install,
        "missing_harness_cli",
        lambda harness: None if harness == "claude-native" else object(),
    )
    monkeypatch.setattr("omnigent.host.smoke_launch.MIN_PROMPT_BYTES", _SMALL_PROMPT_BYTES)

    outcome = CliRunner().invoke(cli, ["host", "smoke-launch"])

    assert outcome.exit_code == 0, outcome.output
    assert outcome.output.splitlines()[0] == "claude-native: ok"


def test_sigterm_during_the_run_cleans_up_and_exits(fake_claude: Path, smoke_parent: Path) -> None:
    """A caller's ``timeout`` sends SIGTERM: the work directory, tmux server and pane go too."""
    command = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "from omnigent.host import smoke_launch;"
            f"smoke_launch._short_temp_parent = lambda: {str(smoke_parent)!r};"
            "smoke_launch.run_smoke_launch(['claude-native'], settle_seconds=60,"
            f" prompt_bytes={_SMALL_PROMPT_BYTES})",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    deadline = time.monotonic() + 30
    while not fake_claude.exists():  # the pane process is up: the run is mid-settle
        assert time.monotonic() < deadline, "the fake harness never launched"
        assert command.poll() is None
        time.sleep(0.1)
    smoke_children = _smoke_children_of(command.pid)
    assert smoke_children, "no smoke child process to stop"

    command.terminate()
    command.wait(timeout=20)

    assert command.returncode != 0
    for child in smoke_children:
        _assert_process_gone(child)
    _assert_nothing_left_behind(fake_claude, smoke_parent)


def test_over_cap_prompt_fails_with_tmux_command_too_long_without_launch_script(
    fake_claude: Path,
) -> None:
    """The 64 KB prompt exercises tmux's 16 KB command cap; this build has no launch script.

    Reference failure: the launch command passing tmux's cap. Once the launch-script
    path (#3104) is in the build this case needs a switch that disables it.
    """
    result = _smoke_claude(prompt_bytes=None)

    if result.status == "ok":
        pytest.skip("launch-script path (#3104) is in this build: nothing exceeds the cap")
    assert result.status == "failed"
    assert "command too long" in result.detail


def test_over_cap_prompt_reaches_the_harness_intact(fake_claude: Path, tmp_path: Path) -> None:
    result = _smoke_claude(prompt_bytes=None)

    if result.status == "failed" and "command too long" in result.detail:
        pytest.skip(
            "the launch-script path (#3104) is not in this build, so the over-cap "
            "prompt cannot reach the harness"
        )
    assert result.status == "ok", result.line()
    argv = json.loads((tmp_path / "harness.argv").read_text())
    delivered = argv[argv.index("--append-system-prompt") + 1]
    assert delivered.startswith(synthetic_startup_prompt()), "prompt arrived altered"


def test_synthetic_prompt_is_over_the_tmux_cap_and_hostile() -> None:
    prompt = synthetic_startup_prompt()

    assert len(prompt.encode()) >= MIN_PROMPT_BYTES
    assert MIN_PROMPT_BYTES > 16 * 1024
    for fragment in ("'", '"', "$(", "`", "ü", "日本語"):
        assert fragment in prompt


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (None, ""),
        ("", ""),
        ("\n  \nfirst line\nsecond", "first line"),
        ("Pane is dead (status 1)\nreal error", "real error"),
        ("x" * 500, "x" * 200),
        (f"error: {synthetic_startup_prompt()[:80]}", "<line withheld>"),
    ],
)
def test_first_error_line(text: str | None, expected: str) -> None:
    assert first_error_line(text) == expected
