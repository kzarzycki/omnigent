"""A delivery-timeout reap must end a wedged ``claude``, not just its tmux session.

These tests run a real tmux pane and real processes. There is no ``slow`` marker
in this suite; like the other tmux tests they skip when tmux is missing.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path

import psutil
import pytest

from omnigent.harnesses.claude_native import bridge
from omnigent.inner import claude_native_executor
from omnigent.inner.claude_native_executor import ClaudeNativeExecutor
from omnigent.inner.executor import ExecutorError

pytestmark = pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("tmux") is None,
    reason="needs POSIX signals and tmux",
)

# The pane's program. Modes (argv[2]): "ignore" ignores SIGTERM but records it,
# "graceful" records SIGTERM then exits 0 after cleanup. SIGHUP (what
# `kill-session` sends) is always ignored, like a wedged claude.
# It also spawns a same-session child and a detached (new session) child.
_PANE = """
import os, signal, subprocess, sys, time
d, mode = sys.argv[1], sys.argv[2]
def mark(name, text=""):
    with open(os.path.join(d, name), "w") as f:
        f.write(text)
signal.signal(signal.SIGHUP, signal.SIG_IGN)
def on_term(*_):
    mark("term")
    if mode == "graceful":
        mark("graceful_exit")
        os._exit(0)
signal.signal(signal.SIGTERM, on_term)
child = subprocess.Popen([sys.executable, "-c",
    "import signal,time;signal.signal(signal.SIGHUP,signal.SIG_IGN);"
    "signal.signal(signal.SIGTERM,signal.SIG_IGN);time.sleep(60)"])
detached = subprocess.Popen([sys.executable, "-c", "import time;time.sleep(60)"],
    start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL)
mark("pids", f"{os.getpid()} {child.pid} {detached.pid}")
time.sleep(60)
"""


def _alive(pid: int) -> bool:
    try:
        return psutil.Process(pid).status() not in (psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD)
    except psutil.NoSuchProcess:
        return False


def _hard_kill(pid: int) -> None:
    with contextlib.suppress(OSError):
        os.kill(pid, signal.SIGKILL)


class _Pane:
    """A real tmux pane running :data:`_PANE`, advertised through ``tmux.json``."""

    def __init__(self, root: Path, mode: str) -> None:
        self.dir = root
        # The bridge must sit under the allowed bridge root, so use the real helper.
        self.bridge_dir = bridge.bridge_dir_for_bridge_id(f"reap-{uuid.uuid4().hex}")
        self.bridge_dir.mkdir(parents=True, exist_ok=True)
        self.sock = Path(tempfile.mkdtemp(prefix="cn")) / "t.sock"
        script = root / "pane.py"
        script.write_text(_PANE)
        subprocess.run(
            [
                "tmux", "-S", str(self.sock), "new-session", "-d", "-s", "claude",
                "-x", "80", "-y", "24", f"{sys.executable} {script} {root} {mode}",
            ],
            check=True,
        )  # fmt: skip
        bridge.write_tmux_target(self.bridge_dir, socket_path=self.sock, tmux_target="claude")
        deadline = time.monotonic() + 10
        while not (root / "pids").exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        main, child, detached = (int(x) for x in (root / "pids").read_text().split())
        self.main, self.child, self.detached = main, child, detached

    def stop(self) -> None:
        subprocess.run(["tmux", "-S", str(self.sock), "kill-server"], check=False)
        for pid in (self.main, self.child, self.detached):
            _hard_kill(pid)
        shutil.rmtree(self.sock.parent, ignore_errors=True)
        shutil.rmtree(self.bridge_dir, ignore_errors=True)


@pytest.fixture
def make_pane(tmp_path: Path) -> Iterator[Callable[[str], _Pane]]:
    panes: list[_Pane] = []

    def _make(mode: str = "ignore") -> _Pane:
        root = tmp_path / f"p{len(panes)}"
        root.mkdir()
        pane = _Pane(root, mode)
        panes.append(pane)
        return pane

    yield _make
    for pane in panes:
        pane.stop()


def test_timeout_reap_ends_pane_tree_but_not_a_detached_job(
    make_pane: Callable[[str], _Pane],
) -> None:
    pane = make_pane("ignore")
    started = time.monotonic()

    bridge.kill_session(pane.bridge_dir, timeout_s=1.0, expected_close=True)

    # Discovery ran against the live pane before it was killed, and reached the
    # descendant, so both processes that ignore SIGHUP and SIGTERM are gone.
    assert not _alive(pane.main)
    assert not _alive(pane.child)
    # A job that moved into its own session is independent background work.
    assert _alive(pane.detached)
    assert time.monotonic() - started < 10


def test_reap_sends_sigterm_first_and_waits_out_the_grace_before_sigkill(
    make_pane: Callable[[str], _Pane],
) -> None:
    pane = make_pane("ignore")
    started = time.monotonic()

    bridge.kill_session(pane.bridge_dir, timeout_s=1.0, expected_close=True)
    elapsed = time.monotonic() - started

    assert (pane.dir / "term").exists()  # SIGTERM arrived before the kill
    assert elapsed >= 1.4  # it survived the grace window, then SIGKILL ended it
    assert not _alive(pane.main)  # kill_session returned only once it was dead


def test_reap_lets_a_cooperative_pane_exit_on_sigterm_without_sigkill(
    make_pane: Callable[[str], _Pane],
) -> None:
    pane = make_pane("graceful")

    bridge.kill_session(pane.bridge_dir, timeout_s=1.0, expected_close=True)

    assert (pane.dir / "graceful_exit").exists()  # ran its own SIGTERM cleanup
    assert not _alive(pane.main)


def test_plain_stop_does_not_escalate(make_pane: Callable[[str], _Pane]) -> None:
    pane = make_pane("ignore")

    bridge.kill_session(pane.bridge_dir, timeout_s=1.0)

    assert not (pane.dir / "term").exists()
    assert _alive(pane.main)  # tmux's SIGHUP alone could not end it


def test_failed_tmux_kill_touches_no_process(
    make_pane: Callable[[str], _Pane], monkeypatch: pytest.MonkeyPatch
) -> None:
    pane = make_pane("ignore")

    def boom(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("tmux command failed")

    monkeypatch.setattr(bridge, "_run_tmux", boom)
    with pytest.raises(RuntimeError):
        bridge.kill_session(pane.bridge_dir, timeout_s=1.0, expected_close=True)

    assert _alive(pane.main)
    assert not (pane.dir / "term").exists()


def test_terminating_already_gone_processes_is_a_no_op() -> None:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    gone = psutil.Process(proc.pid)
    proc.wait()

    bridge._terminate_processes([gone])
    bridge._terminate_processes([])


def _registry_record(config_dir: Path, pid: int, session_id: str, kind: str) -> None:
    sessions = config_dir / "sessions"
    sessions.mkdir(parents=True, exist_ok=True)
    (sessions / f"{pid}.json").write_text(json.dumps({"sessionId": session_id, "kind": kind}))


_SESSION_ID = "11111111-2222-3333-4444-555555555555"


def _worker(bridge_dir: Path | None) -> subprocess.Popen[bytes]:
    env = {k: v for k, v in os.environ.items() if k != bridge.BRIDGE_DIR_ENV_VAR}
    if bridge_dir is not None:
        env[bridge.BRIDGE_DIR_ENV_VAR] = str(bridge_dir)
    return subprocess.Popen(
        [sys.executable, "-c", "import time;time.sleep(60)"], env=env, start_new_session=True
    )


def test_reap_retires_only_the_fast_launcher_worker_this_pane_owns(
    make_pane: Callable[[str], _Pane], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A fast launch pumps the pane to a worker outside its process tree.

    The registry names that worker by Claude session id, but background jobs and
    other terminals can share the id, so only an interactive worker whose process
    carries this pane's bridge directory is owned.
    """
    config = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    pane = make_pane("ignore")
    (pane.bridge_dir / "state.json").write_text(json.dumps({"claude_session_id": _SESSION_ID}))
    owned = _worker(pane.bridge_dir)
    bystanders = {
        "other pane, same session id": (
            _worker(tmp_path / "other-bridge"),
            _SESSION_ID,
            "interactive",
        ),
        "no ownership metadata": (_worker(None), _SESSION_ID, "interactive"),
        "background job": (_worker(pane.bridge_dir), _SESSION_ID, "bg"),
        "different session id": (_worker(pane.bridge_dir), "another-session", "interactive"),
    }  # fmt: skip
    try:
        _registry_record(config, owned.pid, _SESSION_ID, "interactive")
        for process, session_id, kind in bystanders.values():
            _registry_record(config, process.pid, session_id, kind)

        bridge.kill_session(pane.bridge_dir, timeout_s=1.0, expected_close=True)

        owned.wait(timeout=5)
        assert owned.returncode is not None
        for name, (process, _sid, _kind) in bystanders.items():
            assert process.poll() is None, name
    finally:
        for process in [owned, *(p for p, _s, _k in bystanders.values())]:
            process.kill()
            process.wait()


def test_plain_stop_leaves_the_fast_launcher_worker(
    make_pane: Callable[[str], _Pane], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    pane = make_pane("ignore")
    (pane.bridge_dir / "state.json").write_text(json.dumps({"claude_session_id": _SESSION_ID}))
    owned = _worker(pane.bridge_dir)
    try:
        _registry_record(config, owned.pid, _SESSION_ID, "interactive")

        bridge.kill_session(pane.bridge_dir, timeout_s=1.0)

        assert owned.poll() is None
    finally:
        owned.kill()
        owned.wait()


@pytest.mark.asyncio
async def test_a_relayed_message_is_delivered_once_the_wedged_pane_is_really_gone(
    make_pane: Callable[[str], _Pane], monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    The retry reaches a fresh terminal only because the reap ended the old process.

    The replacement refuses (a prompt timeout) while the old worker is alive, as
    a relaunch resuming a conversation a live process still holds does. Nothing
    server-side retries a timed-out relay: the sender's next message is the
    retry, one injection per turn.
    """
    pane = make_pane("ignore")
    delivered: list[str] = []
    attempts: list[str] = []

    def inject(bridge_dir: Path, *, content: str, timeout_s: float = 30.0) -> None:
        del bridge_dir, timeout_s
        attempts.append(content)
        if _alive(pane.main):
            raise bridge.ClaudePromptTimeout("terminal did not become ready")
        delivered.append(content)

    monkeypatch.setattr(claude_native_executor, "inject_user_message", inject)
    executor = ClaudeNativeExecutor(pane.bridge_dir)

    async def turn() -> list[object]:
        return [
            event
            async for event in executor.run_turn(
                messages=[{"role": "user", "content": "hello"}], tools=[], system_prompt=""
            )
        ]

    first = await turn()
    second = await turn()

    assert isinstance(first[0], ExecutorError) and first[0].undelivered is True
    assert not _alive(pane.main)
    assert not isinstance(second[0], ExecutorError)
    assert delivered == ["hello"]
    assert attempts == ["hello", "hello"]


@pytest.mark.asyncio
async def test_a_replacement_that_also_times_out_fails_cleanly_without_retrying(
    make_pane: Callable[[str], _Pane], monkeypatch: pytest.MonkeyPatch
) -> None:
    first_pane = make_pane("ignore")
    second_pane = make_pane("ignore")
    current = [first_pane]
    attempts: list[str] = []

    def inject(bridge_dir: Path, *, content: str, timeout_s: float = 30.0) -> None:
        del bridge_dir, timeout_s
        attempts.append(content)
        raise bridge.ClaudePromptTimeout("terminal did not become ready")

    monkeypatch.setattr(claude_native_executor, "inject_user_message", inject)
    monkeypatch.setattr(
        claude_native_executor,
        "kill_session",
        lambda _bridge_dir, **kwargs: bridge.kill_session(current[0].bridge_dir, **kwargs),
    )
    executor = ClaudeNativeExecutor(first_pane.bridge_dir)

    for expected_pane in (first_pane, second_pane):
        current[0] = expected_pane
        events = [
            event
            async for event in executor.run_turn(
                messages=[{"role": "user", "content": "hello"}], tools=[], system_prompt=""
            )
        ]
        assert len(events) == 1
        assert isinstance(events[0], ExecutorError) and events[0].undelivered is True
        assert not _alive(expected_pane.main)

    assert attempts == ["hello", "hello"]  # one injection per turn, no inner retry loop
