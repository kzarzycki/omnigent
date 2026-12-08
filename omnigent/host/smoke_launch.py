"""Smoke-launch each native harness terminal from this build.

``omnigent host smoke-launch`` starts one short terminal per installed native
harness through the runner's own launch code, checks that its pane process stays
up, and removes everything. It needs no server and sends nothing to the pane, so
no model turn runs.

Each harness runs in a child process whose temp, data and Claude config
directories sit under one private directory. The parent bounds the child's time,
kills every process that names that directory (its tmux server included) and removes
the directory, so a hang or a crash leaves nothing behind. The runner's
``_auto_create_*_terminal`` builder runs unchanged against a terminal registry that
starts the launch request it receives and checks the pane inside that call, so what the
runner keeps alive for a pane (codex's app-server) is still up during the check and is
torn down by the runner's own code.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import uuid
from collections.abc import Collection, Sequence
from pathlib import Path
from typing import Any

import httpx

#: Native harnesses the smoke covers, in output order.
SMOKE_HARNESSES: tuple[str, ...] = ("claude-native", "codex-native", "antigravity-native")

#: Seconds a pane process must stay up after launch.
DEFAULT_SETTLE_SECONDS = 5.0
#: Seconds one harness may take, build and settle included.
DEFAULT_HARNESS_TIMEOUT_SECONDS = 25.0
#: The synthetic startup prompt is at least this many bytes, past tmux's 16 KB cap.
MIN_PROMPT_BYTES = 64 * 1024

_RESULT_PREFIX = "smoke-result: "
_MAX_DETAIL_CHARS = 200
# Launch environment values and argv elements this long are never printed.
_MIN_REDACTED_VALUE_CHARS = 8
# Seconds one CLI ``--version`` probe may take during discovery.
_VERSION_PROBE_TIMEOUT_SECONDS = 5.0
_CLEANUP_TIMEOUT_SECONDS = 5.0
# Startup prompts carry this marker, so a line echoing one is never printed.
_PROMPT_MARKER = "OMNIGENT-SMOKE-PROMPT"
_PROMPT_UNIT = (
    f'{_PROMPT_MARKER} it\'s "quoted" $(echo expanded) `backticks` ${{HOME}} '
    "\\ back\\slash ünïcödé 日本語 🙂\n"
)


@dataclasses.dataclass(frozen=True)
class SmokeResult:
    """One harness's smoke outcome."""

    harness: str
    status: str  # "ok", "failed" or "skipped"
    detail: str = ""

    @property
    def failed(self) -> bool:
        """Whether this harness failed to come up."""
        return self.status == "failed"

    def line(self) -> str:
        """Render ``<harness>: ok``, ``failed: <error>`` or ``skipped: <reason>``."""
        return f"{self.harness}: {self.status}" + (f": {self.detail}" if self.detail else "")


def synthetic_startup_prompt(min_bytes: int | None = None) -> str:
    """Return a startup prompt with quotes, ``$(...)`` and non-ASCII text.

    :param min_bytes: Least encoded size; defaults to :data:`MIN_PROMPT_BYTES`,
        past tmux's 16 KB command cap.
    """
    repeats = (MIN_PROMPT_BYTES if min_bytes is None else min_bytes) // len(
        _PROMPT_UNIT.encode()
    ) + 1
    return _PROMPT_UNIT * repeats


def first_error_line(text: str | None, redact: Collection[str] = ()) -> str:
    """Return the first non-empty line of *text*, bounded, or ``""``.

    A line echoing the startup prompt is dropped. Any substring equal to a
    value in *redact* (the launch environment and argv) is replaced, so
    output never carries them.
    """
    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("Pane is dead ("):
            continue
        if _PROMPT_MARKER in line:
            return "<line withheld>"
        for value in sorted(redact, key=len, reverse=True):
            if len(value) >= _MIN_REDACTED_VALUE_CHARS:
                line = line.replace(value, "<redacted>")
        return line[:_MAX_DETAIL_CHARS]
    return ""


def run_smoke_launch(
    harnesses: Sequence[str] = SMOKE_HARNESSES,
    *,
    settle_seconds: float = DEFAULT_SETTLE_SECONDS,
    harness_timeout_seconds: float = DEFAULT_HARNESS_TIMEOUT_SECONDS,
    prompt_bytes: int | None = None,
) -> list[SmokeResult]:
    """Smoke every harness concurrently and return one result per harness, in order.

    :param harnesses: Harness names to check.
    :param settle_seconds: How long a pane process must stay up.
    :param harness_timeout_seconds: Wall-clock bound for the whole run: CLI
        discovery, every launch and the cleanup start. Harnesses run
        concurrently, so one bound covers all.
    :param prompt_bytes: Least size of the startup prompt; ``None`` uses
        :data:`MIN_PROMPT_BYTES`. Tests shrink it to isolate other behavior.
    """
    work_root = Path(tempfile.mkdtemp(prefix="omni-smoke-", dir=_short_temp_parent()))

    async def run_all() -> dict[str, SmokeResult]:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + harness_timeout_seconds
        statuses = await asyncio.gather(*(_discover_cli(harness) for harness in harnesses))
        launchable = []
        results: dict[str, SmokeResult] = {}
        for harness, (status, detail) in zip(harnesses, statuses, strict=True):
            if status == "absent":
                results[harness] = SmokeResult(harness, "skipped", "not installed")
            elif status == "incompatible":
                results[harness] = SmokeResult(harness, "failed", f"unsupported {detail}")
            else:
                launchable.append(harness)
        launched = await asyncio.gather(
            *(
                _smoke_in_child(
                    harness,
                    work_root / harness,
                    settle_seconds=settle_seconds,
                    timeout_seconds=max(1.0, deadline - loop.time()),
                    bound_seconds=harness_timeout_seconds,
                    prompt_bytes=MIN_PROMPT_BYTES if prompt_bytes is None else prompt_bytes,
                )
                for harness in launchable
            )
        )
        results.update({result.harness: result for result in launched})
        return results

    previous_sigterm = _stop_on_sigterm()
    try:
        by_harness = asyncio.run(run_all())
    finally:
        _reap_run_leftovers(work_root)
        shutil.rmtree(work_root, ignore_errors=True)
        if previous_sigterm is not None:
            signal.signal(signal.SIGTERM, previous_sigterm)
    return [by_harness[harness] for harness in harnesses]


async def _discover_cli(harness: str) -> tuple[str, str]:
    """Classify a harness's CLI without letting a hung ``--version`` stall the run."""
    from omnigent.onboarding.harness_install import harness_cli_status

    return await asyncio.to_thread(harness_cli_status, harness, _VERSION_PROBE_TIMEOUT_SECONDS)


def _stop_on_sigterm() -> Any:
    """Make SIGTERM unwind like Ctrl-C, so a caller's timeout still cleans up.

    :returns: The previous handler to restore, or ``None`` off the main thread.
    """
    if threading.current_thread() is not threading.main_thread():
        return None

    def interrupt(_signum: int, _frame: Any) -> None:
        raise KeyboardInterrupt

    return signal.signal(signal.SIGTERM, interrupt)


def _short_temp_parent() -> str:
    """Parent for the work dir, short enough to keep unix socket paths under their limit."""
    return "/tmp" if os.path.isdir("/tmp") else tempfile.gettempdir()


async def _smoke_in_child(
    harness: str,
    work_dir: Path,
    *,
    settle_seconds: float,
    timeout_seconds: float,
    bound_seconds: float,
    prompt_bytes: int,
) -> SmokeResult:
    """Run one harness's smoke in a child process the parent can always kill."""
    work_dir.mkdir(parents=True)
    env = {
        **os.environ,
        "TMPDIR": str(work_dir),
        "OMNIGENT_DATA_DIR": str(work_dir / "data"),
        "CLAUDE_CONFIG_DIR": str(work_dir / "claude-config"),
        # The runner's builders read the server address; nothing listens here.
        "RUNNER_SERVER_URL": "http://127.0.0.1:9",
    }
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        "-m",
        "omnigent.host.smoke_launch",
        harness,
        str(settle_seconds),
        str(prompt_bytes),
        env=env,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(), timeout=timeout_seconds)
    except TimeoutError:
        return SmokeResult(harness, "failed", f"timed out after {bound_seconds:g}s")
    finally:
        # Before the child dies: its helpers (a hung ``auth status``) may sit in their
        # own process groups, and after it dies nothing links them to it.
        _kill_descendants(process.pid)
        _kill_process_group(process.pid)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(process.wait(), timeout=_CLEANUP_TIMEOUT_SECONDS)
        _reap_run_leftovers(work_dir)
        shutil.rmtree(work_dir, ignore_errors=True)
    return _parse_child_output(harness, stdout.decode(errors="replace"), process.returncode)


def _parse_child_output(harness: str, output: str, returncode: int | None) -> SmokeResult:
    """Read the child's single result line; anything else is a crash."""
    for line in reversed(output.splitlines()):
        if line.startswith(_RESULT_PREFIX):
            try:
                payload = json.loads(line[len(_RESULT_PREFIX) :])
            except ValueError:
                break
            error = first_error_line(str(payload.get("error") or ""))
            if payload.get("ok") is True:
                return SmokeResult(harness, "ok")
            return SmokeResult(harness, "failed", error or "launch failed")
    return SmokeResult(harness, "failed", f"smoke process exited with status {returncode}")


def _kill_descendants(pid: int) -> None:
    """SIGKILL every process below *pid*, however deep and whatever its process group."""
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        listing = subprocess.run(
            ["ps", "-axo", "pid=,ppid="],
            capture_output=True,
            text=True,
            timeout=_CLEANUP_TIMEOUT_SECONDS,
            check=False,
        ).stdout
        children: dict[int, list[int]] = {}
        for line in listing.splitlines():
            fields = line.split()
            if len(fields) == 2 and all(field.isdigit() for field in fields):
                children.setdefault(int(fields[1]), []).append(int(fields[0]))
        pending = list(children.get(pid, []))
        while pending:
            descendant = pending.pop()
            pending.extend(children.get(descendant, []))
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(descendant, signal.SIGKILL)


def _kill_process_group(pid: int) -> None:
    """SIGKILL the child's process group, ignoring one that is already gone."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pid, signal.SIGKILL)


def _reap_run_leftovers(root: Path) -> None:
    """Stop everything the smoke started under *root*: tmux servers, their panes, helpers.

    The work directory is unique to this run, so a process whose command line names it
    belongs to the run, including a tmux server (its socket sits there) and a helper that
    detached from the child's process group.
    """
    _forget_terminal_roots(root)
    _kill_processes_naming(root)


def _kill_processes_naming(root: Path) -> None:
    """SIGKILL every process whose command line contains *root*."""
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        listing = subprocess.run(
            ["ps", "-axww", "-o", "pid=,command="],
            capture_output=True,
            text=True,
            timeout=_CLEANUP_TIMEOUT_SECONDS,
            check=False,
        ).stdout
        for line in listing.splitlines():
            pid_text, _, command = line.strip().partition(" ")
            if str(root) in command and pid_text.isdigit() and int(pid_text) != os.getpid():
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.kill(int(pid_text), signal.SIGKILL)


def _forget_terminal_roots(root: Path) -> None:
    """Drop the host's attribution records for terminals under *root*.

    A terminal closed cleanly removes its own record; one the parent kills does not.
    """
    from omnigent.host.osudo.attribution import remove_terminal_root, terminal_roots_path

    with contextlib.suppress(OSError, ValueError, AttributeError):
        records = json.loads(terminal_roots_path().read_text(encoding="utf-8"))
        for tmux_pid, record in records.items():
            if str(record.get("socket_path", "")).startswith(f"{root}{os.sep}"):
                remove_terminal_root(int(tmux_pid))


# ---------------------------------------------------------------------------
# Child process: build the harness's terminal with the runner's code, start it.
# ---------------------------------------------------------------------------


class _LaunchChecked(Exception):
    """Raised by the checking registry once the pane check passed.

    Carries no arguments, so a logged or printed traceback never shows the launch.
    """


async def _smoke_one_harness(harness: str, settle_seconds: float, prompt_bytes: int) -> None:
    """Build and start one harness's terminal; raise with the reason when it fails."""
    from omnigent.runner.resource_registry import SessionResourceRegistry
    from omnigent.terminals.registry import TerminalExitedDuringLaunch, TerminalRegistry

    class CheckingTerminalRegistry(TerminalRegistry):
        """Starts the runner's launch request, checks the pane, then stops the builder.

        The check runs inside the builder's own launch call, so whatever the
        runner keeps alive for a real pane (codex's app-server) is still up
        while the pane is checked. Raising afterwards makes the builder run
        its own teardown for it.
        """

        async def launch(self, *args: Any, **kwargs: Any) -> Any:
            _remember_launch_secrets(args, kwargs)
            try:
                instance = await super().launch(*args, **kwargs)
            except TerminalExitedDuringLaunch as exited:
                raise RuntimeError(_exit_reason(exited.instance)) from None
            try:
                await _require_alive_for(instance, settle_seconds)
            finally:
                await self.cleanup_conversation(session_id)
            raise _LaunchChecked()

    session_id = f"smoke_{uuid.uuid4().hex[:12]}"
    workspace = Path(tempfile.mkdtemp(prefix="ws-"))
    terminals = CheckingTerminalRegistry()
    resources = SessionResourceRegistry(terminal_registry=terminals)

    def answer_any_request(_request: httpx.Request) -> httpx.Response:
        """Stand in for the server: every session lookup finds a bare session."""
        return httpx.Response(
            200, json={"id": session_id, "workspace": str(workspace), "labels": {}}
        )

    transport = httpx.MockTransport(answer_any_request)
    async with httpx.AsyncClient(transport=transport, base_url="http://smoke.invalid") as client:
        try:
            await _run_runner_builder(
                harness, session_id, resources, client, synthetic_startup_prompt(prompt_bytes)
            )
            raise RuntimeError("the launch code did not request a terminal")
        except _LaunchChecked:
            pass  # the pane stayed up
        finally:
            if harness == "codex-native":
                await _close_codex_app_server(session_id)


def _remember_launch_secrets(args: Sequence[Any], kwargs: dict[str, Any]) -> None:
    """Remember the launch's environment values and argv elements so output can omit them."""
    spec = kwargs.get("spec") or next((a for a in args if hasattr(a, "env")), None)
    if spec is not None:
        _launch_secrets.update(str(value) for value in spec.env.values())
        _launch_secrets.update(str(arg) for arg in spec.args)
        _launch_secrets.add(str(spec.command))


async def _run_runner_builder(
    harness: str,
    session_id: str,
    resources: Any,
    client: httpx.AsyncClient,
    prompt: str,
) -> None:
    """Call the runner's ``_auto_create_*_terminal`` for *harness*.

    It raises :class:`_LaunchChecked` once the pane check passes.
    """
    from omnigent.runner.native import orchestration
    from omnigent.spec.types import AgentSpec, ExecutorSpec

    agent_spec = AgentSpec(
        spec_version=1,
        name="smoke",
        instructions=prompt,
        executor=ExecutorSpec(type="omnigent", config={"harness": harness}),
    )

    def publish(_session_id: str, _event: Any) -> None:
        """Drop events: no client is attached."""

    if harness == "claude-native":
        await orchestration._auto_create_claude_terminal(
            session_id, resources, publish, server_client=client, agent_spec=agent_spec
        )
    elif harness == "codex-native":
        await orchestration._auto_create_codex_terminal(
            session_id, resources, publish, agent_spec=agent_spec, server_client=client
        )
    elif harness == "antigravity-native":
        await orchestration._auto_create_antigravity_terminal(
            session_id, resources, publish, server_client=client, agent_spec=agent_spec
        )
    else:
        raise ValueError(f"no smoke launch for {harness}")


async def _close_codex_app_server(session_id: str) -> None:
    """Stop the app-server the codex builder starts before it launches the TUI."""
    from omnigent.runner.native import orchestration

    app_server = orchestration._AUTO_CODEX_APP_SERVERS.pop(session_id, None)
    if app_server is not None:
        with contextlib.suppress(Exception):
            await app_server.close()


#: What the child never prints: launch environment values and argv elements.
_launch_secrets: set[str] = set()


def _exit_reason(instance: Any) -> str:
    """Describe why a pane process exited: its first output line, else its status."""
    text = first_error_line(
        instance.last_exit_text() or instance.last_pane_text(), _launch_secrets
    )
    if text:
        return text
    return f"exited with status {instance.last_exit_status()}"


async def _require_alive_for(instance: Any, settle_seconds: float) -> None:
    """Raise unless the pane process stays up for *settle_seconds*."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + settle_seconds
    while True:
        if not await instance.is_alive():
            raise RuntimeError(_exit_reason(instance))
        remaining = deadline - loop.time()
        if remaining <= 0:
            return
        await asyncio.sleep(min(0.25, remaining))


def _child_main(argv: Sequence[str]) -> int:
    """Run one harness's smoke and print a single result line."""
    harness, settle_seconds, prompt_bytes = argv[0], float(argv[1]), int(argv[2])
    logging.disable(logging.CRITICAL)
    _launch_secrets.update(os.environ.values())
    try:
        asyncio.run(_smoke_one_harness(harness, settle_seconds, prompt_bytes))
        payload: dict[str, Any] = {"ok": True}
    except BaseException as exc:  # noqa: BLE001 - every failure is a result line
        message = first_error_line(str(exc), _launch_secrets) or type(exc).__name__
        payload = {"ok": False, "error": message}
    sys.stdout.write(_RESULT_PREFIX + json.dumps(payload) + "\n")
    sys.stdout.flush()
    return 0 if payload["ok"] else 1


if __name__ == "__main__":
    # Skip interpreter teardown: a stuck helper thread must not outlive the result line.
    code = _child_main(sys.argv[1:])
    os._exit(code)
