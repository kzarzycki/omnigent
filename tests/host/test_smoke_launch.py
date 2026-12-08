"""``omnigent host smoke-launch``: real tmux, a fake harness binary, the runner's launch code.

The fake ``claude`` stands in for the installed CLI. Each test runs the smoke in
its child process exactly as the command does, so the runner's
``_auto_create_claude_terminal`` builds the terminal and real tmux runs it.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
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
from omnigent.inner import terminal as terminal_mod
from omnigent.onboarding import harness_install

pytestmark = pytest.mark.skipif(shutil.which("tmux") is None, reason="requires a real tmux binary")

# Behaviour comes from FAKE_HARNESS_MODE: stay up, exit at once or later, or echo argv then exit.
_FAKE_CLAUDE = """#!{python}
import json, os, pathlib, subprocess, sys, time

args = sys.argv[1:]
mode = os.environ.get("FAKE_HARNESS_MODE", "stay")
record = pathlib.Path(os.environ["FAKE_HARNESS_DIR"])
if args[:1] == ["--version"]:
    with (record / "versions.count").open("a") as counted:
        counted.write("probe\\n")
    if mode.endswith("-then-hang") and (record / "versions.count").read_text().count("probe") > 1:
        time.sleep(120)
    if mode == "hang-version":
        time.sleep(120)
    versions = {{
        "old-version": "0.0.1 (Claude Code)",
        "old-then-hang": "0.0.1 (Claude Code)",
        "garbled-then-hang": "not a version",
        "garbled-version": "not a version",
    }}
    print(versions.get(mode, "9.9.9 (Claude Code)"))
    sys.exit(0)
if args[:2] == ["auth", "status"]:  # answers as the real CLI does: a JSON line, exit 0
    (record / "auth.pid").write_text(str(os.getpid()))
    if mode == "hang-auth":
        time.sleep(120)
    print(json.dumps({{"loggedIn": True, "authMethod": "claude.ai"}}))
    sys.exit(0)
if "-p" in args:  # the runner's model-catalog probe: no answer, exit
    (record / "probe.pid").write_text(str(os.getpid()))
    if mode == "probe-helper":  # a detached helper whose argv names nothing of the run
        helper = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(120)"], start_new_session=True
        )
        (record / "helper.pid").write_text(str(helper.pid))
        time.sleep(120)
    if mode == "hang-probe":
        time.sleep(120)
    sys.exit(1)
if "--mcp-config" not in args:  # neither a probe the fake knows nor the pane launch
    (record / "unexpected").write_text(json.dumps(args))
    sys.exit(2)
pathlib.Path(os.environ["FAKE_HARNESS_PID_FILE"]).write_text(str(os.getpid()))
pathlib.Path(os.environ["FAKE_HARNESS_ARGV_FILE"]).write_text(json.dumps(args))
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
if mode == "leak-env":  # a diagnostic naming an environment value, without the prompt marker
    print("config error: bad value " + os.environ["FAKE_LAUNCH_VALUE"], file=sys.stderr)
    sys.exit(2)
if mode == "silent-exit":
    sys.exit(3)
if mode == "leak-runner-env":  # a value only the runner's launch code puts in the environment
    print("cannot source " + os.environ["CLAUDE_ENV_FILE"], file=sys.stderr)
    sys.exit(2)
if mode == "leak-argv":  # a diagnostic naming an argv element, without the prompt marker
    print("cannot read " + args[args.index("--settings") + 1], file=sys.stderr)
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
    monkeypatch.setenv("FAKE_HARNESS_DIR", str(tmp_path))
    monkeypatch.setenv("FAKE_LAUNCH_VALUE", "launch-env-value-0042")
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

    assert result == SmokeResult("claude-native", "failed", "fatal: unknown option …")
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
    monkeypatch.setattr(
        harness_install, "harness_cli_status", lambda harness, timeout=None: ("absent", "")
    )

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
        "harness_cli_status",
        lambda harness, timeout=None: (
            ("ready", "") if harness == "claude-native" else ("absent", "")
        ),
    )

    outcome = CliRunner().invoke(cli, ["host", "smoke-launch"])

    assert outcome.exit_code == 1
    assert outcome.output.splitlines() == [
        "claude-native: failed: fatal: unknown option …",
        "codex-native: skipped: not installed",
        "antigravity-native: skipped: not installed",
    ]


def test_command_exits_0_when_every_harness_is_ok_or_skipped(
    fake_claude: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        harness_install,
        "harness_cli_status",
        lambda harness, timeout=None: (
            ("ready", "") if harness == "claude-native" else ("absent", "")
        ),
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


def _run_child_with_launch_script(
    tmp_path: Path, smoke_parent: Path, *, launch_script_enabled: bool
) -> tuple[SmokeResult, bool]:
    """Run one claude-native child with the default 64 KB prompt, the launch-script path on or off.

    The child is the command's own (``_child_main``), started as the parent starts it, with the
    path switched off by raising its size threshold past any command. A spy records whether the
    terminal code wrote a launch script.

    :returns: The result and whether a launch script was written.
    """
    work_dir = Path(tempfile.mkdtemp(dir=smoke_parent))
    marker = tmp_path / "launch-script.written"
    code = f"""
import pathlib
from omnigent.host import smoke_launch
from omnigent.inner import terminal

if not {launch_script_enabled!r}:
    terminal._TMUX_INLINE_COMMAND_MAX_BYTES = 10**9
real_write = terminal._write_private_launch_file

def spy(path, content):
    if path.name == terminal._LAUNCH_SCRIPT_FILENAME:
        pathlib.Path({str(marker)!r}).write_text("written")
    return real_write(path, content)

terminal._write_private_launch_file = spy
prompt_bytes = str(smoke_launch.MIN_PROMPT_BYTES)
raise SystemExit(smoke_launch._child_main(["claude-native", "1", prompt_bytes]))
"""
    env = {
        **os.environ,
        "TMPDIR": str(work_dir),
        "OMNIGENT_DATA_DIR": str(work_dir / "data"),
        "CLAUDE_CONFIG_DIR": str(work_dir / "claude-config"),
        "RUNNER_SERVER_URL": "http://127.0.0.1:9",
    }
    try:
        finished = subprocess.run(
            [sys.executable, "-I", "-c", code],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    finally:
        smoke_launch._reap_run_leftovers(work_dir)
        shutil.rmtree(work_dir, ignore_errors=True)
    result = smoke_launch._parse_child_output(
        "claude-native", finished.stdout, finished.returncode
    )
    return result, marker.exists()


needs_launch_script_path = pytest.mark.skipif(
    not hasattr(terminal_mod, "_TMUX_INLINE_COMMAND_MAX_BYTES"),
    reason="this build has no launch-script path (#3104): a long pane command cannot be shortened",
)


@needs_launch_script_path
def test_over_cap_prompt_fails_with_command_too_long_when_launch_script_is_disabled(
    fake_claude: Path, tmp_path: Path, smoke_parent: Path
) -> None:
    """Reference failure: a launch command past tmux's 16 KB cap with no script to shorten it."""
    result, script_written = _run_child_with_launch_script(
        tmp_path, smoke_parent, launch_script_enabled=False
    )

    assert not script_written, "the launch-script path was not disabled"
    assert result.status == "failed"
    assert "command too long" in result.detail


@needs_launch_script_path
def test_over_cap_prompt_reaches_the_harness_intact_through_the_launch_script(
    fake_claude: Path, tmp_path: Path, smoke_parent: Path
) -> None:
    result, script_written = _run_child_with_launch_script(
        tmp_path, smoke_parent, launch_script_enabled=True
    )

    assert script_written, "the over-cap prompt did not go through a launch script"
    assert result == SmokeResult("claude-native", "ok")
    argv = json.loads((tmp_path / "harness.argv").read_text())
    delivered = argv[argv.index("--append-system-prompt") + 1]
    assert delivered.startswith(synthetic_startup_prompt()), "prompt arrived altered"
    assert len(delivered.encode()) > 16 * 1024


def test_cli_with_default_prompt_and_settle_is_ok_for_a_staying_harness(
    fake_claude: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The command as run on a host: default prompt, default settle, default timeouts."""
    monkeypatch.setattr(
        harness_install,
        "harness_cli_status",
        lambda harness, timeout=None: (
            ("ready", "") if harness == "claude-native" else ("absent", "")
        ),
    )
    if not hasattr(terminal_mod, "_TMUX_INLINE_COMMAND_MAX_BYTES"):
        pytest.skip("this build has no launch-script path (#3104): the 64 KB prompt cannot start")

    outcome = CliRunner().invoke(cli, ["host", "smoke-launch"])

    assert outcome.exit_code == 0, outcome.output
    assert outcome.output.splitlines()[0] == "claude-native: ok"
    assert not (tmp_path / "unexpected").exists(), "the runner invoked the CLI in an unknown way"


def test_harness_with_a_hung_version_probe_is_bounded_by_the_run_timeout(
    fake_claude: Path, smoke_parent: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Discovery is inside the bound: the hung probe's 5 s leave the launch too little time."""
    monkeypatch.setenv("FAKE_HARNESS_MODE", "hang-version")
    started = time.monotonic()

    result = _smoke_claude(settle_seconds=1.0, timeout_seconds=6.0)

    assert result == SmokeResult("claude-native", "failed", "timed out after 6s")
    assert time.monotonic() - started < 6 + 8  # the bound plus cleanup
    _assert_nothing_left_behind(fake_claude, smoke_parent)


@pytest.mark.parametrize(
    ("mode", "found"), [("old-version", "0.0.1"), ("garbled-version", "unknown")]
)
def test_installed_cli_outside_the_supported_versions_fails_rather_than_skips(
    fake_claude: Path, monkeypatch: pytest.MonkeyPatch, mode: str, found: str
) -> None:
    monkeypatch.setenv("FAKE_HARNESS_MODE", mode)

    result = _smoke_claude()

    assert result.status == "failed"
    assert result.detail.startswith(f"unsupported version {found} requires ")
    assert not fake_claude.exists(), "an unsupported CLI must not be launched"


def test_error_line_naming_an_environment_value_is_redacted(
    fake_claude: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_HARNESS_MODE", "leak-env")

    result = _smoke_claude(settle_seconds=10.0)

    assert result.status == "failed"
    assert "launch-env-value-0042" not in result.line()
    assert result.detail == "config error: bad value …"


def test_error_line_naming_a_value_the_runner_added_to_the_environment_is_redacted(
    fake_claude: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CLAUDE_ENV_FILE", raising=False)
    monkeypatch.setenv("FAKE_HARNESS_MODE", "leak-runner-env")

    result = _smoke_claude(settle_seconds=10.0)

    assert result == SmokeResult("claude-native", "failed", "cannot source …")


def test_error_line_naming_an_argv_element_is_redacted(
    fake_claude: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_HARNESS_MODE", "leak-argv")

    result = _smoke_claude(settle_seconds=10.0)

    assert result == SmokeResult("claude-native", "failed", "cannot read …")


def test_hung_probe_in_its_own_process_group_is_killed_on_timeout(
    fake_claude: Path, tmp_path: Path, smoke_parent: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The runner's CLI probes run detached; their command lines name no work directory."""
    monkeypatch.setenv("FAKE_HARNESS_MODE", "hang-probe")

    result = _smoke_claude(settle_seconds=1.0, timeout_seconds=15.0)

    assert result.status == "failed"
    probe_pid = tmp_path / "probe.pid"
    assert probe_pid.exists(), "the runner never ran its probe"
    _assert_process_gone(int(probe_pid.read_text()))
    assert not fake_claude.exists(), "the pane was launched past a hung probe"
    _assert_nothing_left_behind(fake_claude, smoke_parent)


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
        ("x" * 500, "…"),
        (f"error: {synthetic_startup_prompt()[:80]}", "<line withheld>"),
        ("Error: not logged in", "Error: not logged in"),
        ("Please run login again.", "Please run login again."),
        # a token, a path, a URL and key=value each become an ellipsis
        (
            "bad key sk-ant-api03-AbCdEf0123456789 at /home/me/.claude/x.json "
            "via https://example.com/a?b=c with mode=fast",
            "bad key … at … via … with …",
        ),
        ("auth failed (code 401): 'quoted' \"text\" a1b2c3d4e5f60718", "auth failed … … … … …"),
        ("tmux launch failed (rc=1): command too long", "tmux launch failed: command too long"),
        ("word " * 100, ("word " * 100).strip()[:160]),
    ],
)
def test_first_error_line(text: str | None, expected: str) -> None:
    assert first_error_line(text) == expected


def test_first_error_line_replaces_known_values_before_the_word_policy() -> None:
    line = first_error_line("failed using hunter2hunter2 now", redact=["hunter2hunter2"])

    assert line == "failed using … now"


def test_first_error_line_is_capped_at_160_characters() -> None:
    assert len(first_error_line(" ".join(["word"] * 100))) == 160


def test_harness_that_exits_silently_reports_its_exit_code(
    fake_claude: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_HARNESS_MODE", "silent-exit")

    result = _smoke_claude(settle_seconds=10.0)

    assert result == SmokeResult("claude-native", "failed", "exited with code 3")


@pytest.mark.parametrize(
    ("mode", "found"), [("old-then-hang", "0.0.1"), ("garbled-then-hang", "unknown")]
)
def test_cli_probes_each_version_once_and_stays_in_the_bound(
    fake_claude: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, found: str
) -> None:
    """One probe gives the classification and the text; a second would hang.

    An unparseable answer is not cached, so only the garbled case would probe twice.
    """
    monkeypatch.setenv("FAKE_HARNESS_MODE", mode)
    started = time.monotonic()

    result = _smoke_claude(settle_seconds=1.0, timeout_seconds=12.0)

    assert result.status == "failed"
    assert result.detail.startswith(f"unsupported version {found} requires ")
    assert time.monotonic() - started < 8
    assert (tmp_path / "versions.count").read_text().count("probe") == 1


def test_discovery_that_outlasts_the_deadline_fails_at_the_deadline(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The deadline is enforced by the parent, whatever a probe thread is doing."""

    async def never_answers(_harness: str) -> tuple[str, str]:
        await asyncio.sleep(60)
        return "ready", ""

    monkeypatch.setattr(smoke_launch, "_discover_cli", never_answers)
    started = time.monotonic()

    async def run() -> smoke_launch.SmokeResult:
        loop = asyncio.get_running_loop()
        return await smoke_launch._smoke_harness(
            "claude-native",
            tmp_path / "work",
            deadline=loop.time() + 1.0,
            bound_seconds=1.0,
            settle_seconds=1.0,
            prompt_bytes=_SMALL_PROMPT_BYTES,
        )

    result = asyncio.run(run())

    assert result == SmokeResult("claude-native", "failed", "timed out after 1s")
    assert time.monotonic() - started < 5
    assert not (tmp_path / "work").exists(), "a child was started past the deadline"


def test_kill_tracked_spares_a_reused_pid_with_another_start_time() -> None:
    sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        table = smoke_launch._process_table()
        started = table[sleeper.pid][1]
        unrelated_root = 2**22 + 1  # no such process: only the recorded pids are candidates

        smoke_launch._kill_tracked(unrelated_root, {sleeper.pid: "another start time"})
        assert sleeper.poll() is None, "a process with another start time was killed"

        smoke_launch._kill_tracked(unrelated_root, {sleeper.pid: started})
        assert sleeper.wait(timeout=10) == -signal.SIGKILL
    finally:
        sleeper.kill()
        sleeper.wait()


def test_helper_outliving_its_dead_parent_chain_is_killed_by_start_time(
    fake_claude: Path, tmp_path: Path, smoke_parent: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The child dies by SIGKILL; a detached helper whose argv names no work dir still goes."""
    monkeypatch.setenv("FAKE_HARNESS_MODE", "probe-helper")
    run = subprocess.Popen(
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
    helper_file = tmp_path / "helper.pid"
    deadline = time.monotonic() + 40
    while not helper_file.exists():
        assert time.monotonic() < deadline, "the runner never ran its probe"
        assert run.poll() is None
        time.sleep(0.1)
    time.sleep(2)  # custom-lint: disable=sleep-then-assert -- no signal when the poll saw it
    (smoke_child,) = _smoke_children_of(run.pid)
    helper_pid = int(helper_file.read_text())
    assert _is_running(helper_pid)

    os.kill(smoke_child, signal.SIGKILL)
    run.wait(timeout=30)

    _assert_process_gone(helper_pid)
