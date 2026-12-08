"""Smoke-launch each native harness terminal from this build.

``omnigent host smoke-launch`` starts one short terminal per installed native
harness through the runner's own launch code, checks that its pane process stays
up, and removes everything. It needs no server and sends nothing to the pane, so
no model turn runs. The runner's ``_auto_create_*_terminal`` builder runs unchanged
against a terminal registry that starts the launch request it receives and checks
the pane inside that call, so what the runner keeps alive for a pane (codex's
app-server) is still up during the check and is torn down by the runner's own code.

Contract

* **One deadline.** The parent enforces a single wall-clock deadline
  (``harness_timeout_seconds``) over CLI discovery and every launch. Each CLI's
  ``--version`` is probed once, with a short timeout, and that one answer gives both
  the classification (absent, unsupported, usable) and the "unsupported version"
  text. Past the deadline nothing new starts and the harness fails with
  ``timed out after Ns``. Ceiling: cleanup after the deadline is bounded by fixed
  per-step timeouts (seconds), not by the deadline, and a probe thread already
  running ends within its own probe timeout.
* **Output is safe by construction.** Per harness one line: ``ok``, ``skipped: not
  installed``, or ``failed: <cause>``. A cause the smoke produces itself is one of a
  fixed set printed verbatim (``tmux launch failed: command too long``, ``timed out
  after Ns``, ``unsupported version V requires R``, ``exited with code N``). Any
  other harness text is reduced to plain words: a token made only of letters (plus
  trailing punctuation) of at most 24 characters survives, every other token (digits,
  paths, URLs, ``key=value``, quotes, base64 or hex) becomes ``…``, and the line is
  capped at 160 characters. Lines echoing the startup prompt are withheld and known
  launch environment values and argv elements are replaced first, as a first pass.
  Argv, prompt and environment are never printed.
* **Cleanup does not depend on the child staying alive.** Each harness runs in a
  child process whose temp, data and Claude config directories sit under one private
  directory. While the child runs the parent records every process in its tree
  (pid plus start time) at most every 0.5 s. Cleanup SIGKILLs each recorded process
  still alive with the same start time, then the child's group, then every process
  whose command line names the work directory (its tmux server included), drops the
  host's terminal attribution record and removes the directory. Ceiling: a helper
  that detaches and whose parent chain exits within one poll interval is not tracked
  (the environment cannot serve as a marker: macOS does not let ``ps`` read another
  process's environment).
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import logging
import os
import re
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
_MAX_DETAIL_CHARS = 160
# Harness text keeps only plain words of at most this many letters.
_MAX_WORD_CHARS = 24
_ELLIPSIS = "…"
# Seconds between snapshots of the child's process tree.
_TRACK_INTERVAL_SECONDS = 0.5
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


_PLAIN_WORD = re.compile(rf"[A-Za-z]{{1,{_MAX_WORD_CHARS}}}[.,;:!?]*")
_COMMAND_TOO_LONG = "tmux launch failed: command too long"


def first_error_line(text: str | None, redact: Collection[str] = ()) -> str:
    """Return the first non-empty line of *text* as plain words, bounded, or ``""``.

    The known fixed cause ``command too long`` is printed verbatim. A line echoing
    the startup prompt is withheld. Any substring equal to a value in *redact* is
    replaced first; then every token that is not a plain word becomes ``…``, so
    arbitrary harness output cannot carry an argument, path, URL or secret.
    """
    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("Pane is dead ("):
            continue
        if _PROMPT_MARKER in line:
            return "<line withheld>"
        if "command too long" in line:
            return _COMMAND_TOO_LONG
        for value in sorted(redact, key=len, reverse=True):
            if len(value) >= _MIN_REDACTED_VALUE_CHARS:
                line = line.replace(value, _ELLIPSIS)
        words = [token if _PLAIN_WORD.fullmatch(token) else _ELLIPSIS for token in line.split()]
        return " ".join(words)[:_MAX_DETAIL_CHARS]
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
        deadline = asyncio.get_running_loop().time() + harness_timeout_seconds
        results = await asyncio.gather(
            *(
                _smoke_harness(
                    harness,
                    work_root / harness,
                    deadline=deadline,
                    bound_seconds=harness_timeout_seconds,
                    settle_seconds=settle_seconds,
                    prompt_bytes=MIN_PROMPT_BYTES if prompt_bytes is None else prompt_bytes,
                )
                for harness in harnesses
            )
        )
        return {result.harness: result for result in results}

    previous_sigterm = _stop_on_sigterm()
    try:
        by_harness = asyncio.run(run_all())
    finally:
        _reap_run_leftovers(work_root)
        shutil.rmtree(work_root, ignore_errors=True)
        if previous_sigterm is not None:
            signal.signal(signal.SIGTERM, previous_sigterm)
    return [by_harness[harness] for harness in harnesses]


async def _smoke_harness(
    harness: str,
    work_dir: Path,
    *,
    deadline: float,
    bound_seconds: float,
    settle_seconds: float,
    prompt_bytes: int,
) -> SmokeResult:
    """Discover one harness's CLI and launch it, all before the loop-clock *deadline*."""
    loop = asyncio.get_running_loop()
    timed_out = SmokeResult(harness, "failed", f"timed out after {bound_seconds:g}s")
    try:
        status, detail = await asyncio.wait_for(
            _discover_cli(harness), timeout=max(0.0, deadline - loop.time())
        )
    except TimeoutError:
        return timed_out
    if status == "absent":
        return SmokeResult(harness, "skipped", "not installed")
    if status == "incompatible":
        return SmokeResult(harness, "failed", f"unsupported {detail}")
    return await _smoke_in_child(
        harness,
        work_dir,
        settle_seconds=settle_seconds,
        timeout_seconds=max(0.0, deadline - loop.time()),
        bound_seconds=bound_seconds,
        prompt_bytes=prompt_bytes,
    )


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
    tracked: dict[int, str] = {}
    tracker = asyncio.create_task(_track_process_tree(process.pid, tracked))
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(), timeout=timeout_seconds)
    except TimeoutError:
        return SmokeResult(harness, "failed", f"timed out after {bound_seconds:g}s")
    finally:
        tracker.cancel()
        # What the tree held while the child ran, plus what it holds now: a helper that
        # outlives its parent chain is no longer linked to the child.
        _kill_tracked(process.pid, tracked)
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
            if payload.get("ok") is True:
                return SmokeResult(harness, "ok")
            # The child already reduced its text to plain words; only the bound applies.
            error = str(payload.get("error") or "")[:_MAX_DETAIL_CHARS]
            return SmokeResult(harness, "failed", error or "launch failed")
    return SmokeResult(harness, "failed", f"smoke process exited with code {returncode}")


def _process_table() -> dict[int, tuple[int, str]]:
    """Map every process id to ``(parent id, start time)`` from one ``ps`` snapshot."""
    table: dict[int, tuple[int, str]] = {}
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        listing = subprocess.run(
            ["ps", "-axo", "pid=,ppid=,lstart="],
            capture_output=True,
            text=True,
            timeout=_CLEANUP_TIMEOUT_SECONDS,
            check=False,
        ).stdout
        for line in listing.splitlines():
            fields = line.split(None, 2)
            if len(fields) == 3 and fields[0].isdigit() and fields[1].isdigit():
                table[int(fields[0])] = (int(fields[1]), " ".join(fields[2].split()))
    return table


def _tree_below(table: dict[int, tuple[int, str]], root_pid: int) -> dict[int, str]:
    """The processes below *root_pid* in *table*, as ``{pid: start time}``."""
    children: dict[int, list[int]] = {}
    for pid, (parent, _started) in table.items():
        children.setdefault(parent, []).append(pid)
    below: dict[int, str] = {}
    pending = list(children.get(root_pid, []))
    while pending:
        pid = pending.pop()
        below[pid] = table[pid][1]
        pending.extend(children.get(pid, []))
    return below


async def _track_process_tree(root_pid: int, tracked: dict[int, str]) -> None:
    """Record every process seen below *root_pid*, with its start time, until cancelled.

    A pid is only ever matched with the start time it was seen with, so a pid the
    system reuses later is not mistaken for a helper.
    """
    # ponytail: a helper that detaches and whose parent chain exits within one poll
    # interval is never seen here; the work-directory sweep is the only thing left for it.
    while True:
        tracked.update(_tree_below(await asyncio.to_thread(_process_table), root_pid))
        await asyncio.sleep(_TRACK_INTERVAL_SECONDS)


def _kill_tracked(root_pid: int, tracked: dict[int, str]) -> None:
    """SIGKILL each recorded process still running with its recorded start time.

    Also kills whatever is below *root_pid* right now.
    """
    table = _process_table()
    doomed = {pid for pid, started in tracked.items() if table.get(pid, (0, None))[1] == started}
    doomed.update(_tree_below(table, root_pid))
    for pid in doomed:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.kill(pid, signal.SIGKILL)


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


class _SmokeFailure(RuntimeError):
    """A failure whose message is already safe to print (see the module contract)."""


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
                raise _SmokeFailure(_exit_reason(exited.instance)) from None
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
    return f"exited with code {instance.last_exit_status()}"


async def _require_alive_for(instance: Any, settle_seconds: float) -> None:
    """Raise unless the pane process stays up for *settle_seconds*."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + settle_seconds
    while True:
        if not await instance.is_alive():
            raise _SmokeFailure(_exit_reason(instance))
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
        message = (
            str(exc)
            if isinstance(exc, _SmokeFailure)
            else first_error_line(str(exc), _launch_secrets) or type(exc).__name__
        )
        payload = {"ok": False, "error": message}
    sys.stdout.write(_RESULT_PREFIX + json.dumps(payload) + "\n")
    sys.stdout.flush()
    return 0 if payload["ok"] else 1


if __name__ == "__main__":
    # Skip interpreter teardown: a stuck helper thread must not outlive the result line.
    code = _child_main(sys.argv[1:])
    os._exit(code)
