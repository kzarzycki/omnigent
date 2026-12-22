"""A delivery-timeout reap must end a wedged ``claude``, not just its tmux session.

These tests run a real tmux pane and real processes. There is no ``slow`` marker
in this suite; like the other tmux tests they skip when tmux is missing.
"""

from __future__ import annotations

import contextlib
import io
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
    if mode == "slowterm":
        time.sleep(0.25)  # a flush that SIGKILL, sent too early, would cut off
        mark("flushed")
        os._exit(0)
signal.signal(signal.SIGTERM, on_term)
child = subprocess.Popen([sys.executable, "-c",
    "import signal,time;signal.signal(signal.SIGHUP,signal.SIG_IGN);"
    "signal.signal(signal.SIGTERM,signal.SIG_IGN);time.sleep(60)"])
detached = subprocess.Popen([sys.executable, "-c", "import time;time.sleep(60)"],
    start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL)
flags = sys.argv[3:]
if "detached-launcher" in flags:
    # A forwarder that detached into its own session, holding a pty for its own worker.
    subprocess.Popen([sys.executable, "-c", '''
import os, subprocess, sys, time
master, slave = os.openpty()
w = subprocess.Popen([sys.executable, "-c", "import time;time.sleep(60)"],
    stdin=slave, stdout=slave, stderr=slave, start_new_session=True)
os.close(slave)
open(sys.argv[1], "w").write(f"{os.getpid()} {w.pid}")
time.sleep(60)
''', os.path.join(d, "detached_forwarder")], start_new_session=True,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    while not os.path.exists(os.path.join(d, "detached_forwarder")):
        time.sleep(0.02)
    time.sleep(0.1)
workers = []
if "launcher" in flags:
    # A fast launcher: pumps this pane to workers that run on a pty it holds.
    master, slave = os.openpty()
    workers = [subprocess.Popen([sys.executable, "-c", "import time;time.sleep(60)"],
        stdin=slave, stdout=slave, stderr=slave, start_new_session=True) for _ in range(3)]
    os.close(slave)
mark("workers", " ".join(str(w.pid) for w in workers))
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

    def __init__(
        self, root: Path, mode: str, *, launcher: bool = False, detached_launcher: bool = False
    ) -> None:
        self.dir = root
        # The bridge must sit under the allowed bridge root, so use the real helper.
        self.bridge_dir = bridge.bridge_dir_for_bridge_id(f"reap-{uuid.uuid4().hex}")
        self.bridge_dir.mkdir(parents=True, exist_ok=True)
        self.sock = Path(tempfile.mkdtemp(prefix="cn")) / "t.sock"
        script = root / "pane.py"
        script.write_text(_PANE)
        command = " ".join(
            [
                sys.executable,
                str(script),
                str(root),
                mode,
                *(["launcher"] if launcher else []),
                *(["detached-launcher"] if detached_launcher else []),
            ]
        )
        subprocess.run(
            [
                "tmux", "-S", str(self.sock), "new-session", "-d", "-s", "claude",
                "-x", "80", "-y", "24", command,
            ],
            check=True,
        )  # fmt: skip
        bridge.write_tmux_target(self.bridge_dir, socket_path=self.sock, tmux_target="claude")
        deadline = time.monotonic() + 10
        while not (root / "pids").exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        main, child, detached = (int(x) for x in (root / "pids").read_text().split())
        self.main, self.child, self.detached = main, child, detached
        self.workers = [int(x) for x in (root / "workers").read_text().split()]
        self.detached_forwarder: list[int] = []
        if (root / "detached_forwarder").exists():
            self.detached_forwarder = [
                int(x) for x in (root / "detached_forwarder").read_text().split()
            ]

    def stop(self) -> None:
        subprocess.run(["tmux", "-S", str(self.sock), "kill-server"], check=False)
        for pid in (self.main, self.child, self.detached, *self.workers, *self.detached_forwarder):
            _hard_kill(pid)
        shutil.rmtree(self.sock.parent, ignore_errors=True)
        shutil.rmtree(self.bridge_dir, ignore_errors=True)


@pytest.fixture
def make_pane(tmp_path: Path) -> Iterator[Callable[[str], _Pane]]:
    panes: list[_Pane] = []

    def _make(
        mode: str = "ignore", *, launcher: bool = False, detached_launcher: bool = False
    ) -> _Pane:
        root = tmp_path / f"p{len(panes)}"
        root.mkdir()
        pane = _Pane(root, mode, launcher=launcher, detached_launcher=detached_launcher)
        panes.append(pane)
        return pane

    yield _make
    for pane in panes:
        pane.stop()


def test_timeout_reap_ends_pane_tree_but_not_a_detached_job(
    make_pane: Callable[..., _Pane],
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
    make_pane: Callable[..., _Pane],
) -> None:
    pane = make_pane("ignore")
    started = time.monotonic()

    bridge.kill_session(pane.bridge_dir, timeout_s=1.0, expected_close=True)
    elapsed = time.monotonic() - started

    assert (pane.dir / "term").exists()  # SIGTERM arrived before the kill
    assert elapsed >= 1.4  # it survived the grace window, then SIGKILL ended it
    assert not _alive(pane.main)  # kill_session returned only once it was dead


def test_reap_lets_a_cooperative_pane_exit_on_sigterm_without_sigkill(
    make_pane: Callable[..., _Pane],
) -> None:
    pane = make_pane("graceful")

    bridge.kill_session(pane.bridge_dir, timeout_s=1.0, expected_close=True)

    assert (pane.dir / "graceful_exit").exists()  # ran its own SIGTERM cleanup
    assert not _alive(pane.main)


def test_reap_waits_for_a_slow_cooperative_exit_before_sigkill(
    make_pane: Callable[..., _Pane],
) -> None:
    """A pane that needs a moment to flush on SIGTERM gets the grace window, not SIGKILL."""
    pane = make_pane("slowterm")

    bridge.kill_session(pane.bridge_dir, timeout_s=1.0, expected_close=True)

    assert (pane.dir / "flushed").exists()
    assert not _alive(pane.main)


def test_terminating_a_zombie_returns_at_once() -> None:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    ps = psutil.Process(proc.pid)
    deadline = time.monotonic() + 5
    while ps.status() != psutil.STATUS_ZOMBIE and time.monotonic() < deadline:
        time.sleep(0.01)
    started = time.monotonic()

    bridge._terminate_processes([ps])

    assert time.monotonic() - started < 1.0  # a zombie is gone, not a grace-window wait
    proc.wait()


def test_plain_stop_does_not_escalate(make_pane: Callable[[str], _Pane]) -> None:
    pane = make_pane("ignore")

    bridge.kill_session(pane.bridge_dir, timeout_s=1.0)

    assert not (pane.dir / "term").exists()
    assert _alive(pane.main)  # tmux's SIGHUP alone could not end it


def test_failed_tmux_kill_touches_no_process(
    make_pane: Callable[..., _Pane], monkeypatch: pytest.MonkeyPatch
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


def _plain_worker() -> subprocess.Popen[bytes]:
    return subprocess.Popen([sys.executable, "-c", "import time;time.sleep(60)"])


_NEEDS_PROCFS = pytest.mark.skipif(
    not Path("/proc/self/fdinfo").is_dir(), reason="requires Linux procfs"
)


@pytest.mark.parametrize("target", ["/dev/ptmx", "/dev/pts/ptmx", "/some/devpts/ptmx"])
def test_pty_master_is_recognized_by_either_ptmx_spelling(
    target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    holder = type("Holder", (), {"pid": 424242})()
    real_open = open

    monkeypatch.setattr(os, "listdir", lambda path: ["3", "4"])
    monkeypatch.setattr(
        os, "readlink", lambda path: target if str(path).endswith("/3") else "/dev/null"
    )

    def fake_open(path: object, *args: object, **kwargs: object) -> object:
        if str(path) == "/proc/424242/fdinfo/3":
            return io.StringIO("pos:\t0\ntty-index:\t7\n")
        return real_open(path, *args, **kwargs)  # type: ignore[call-overload]

    monkeypatch.setattr("builtins.open", fake_open)

    assert bridge._pty_slaves_with_master_in([holder]) == {"/dev/pts/7"}


@_NEEDS_PROCFS
def test_reap_retires_only_the_fast_launcher_worker_this_pane_owns(
    make_pane: Callable[..., _Pane], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A fast launch pumps the pane to a worker outside its process tree.

    The registry names that worker by Claude session id, but background jobs and
    other terminals can share the id, so only an interactive worker running on a
    pty whose master the pane's own tree holds is owned.
    """
    config = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    pane = make_pane("ignore", launcher=True)
    (pane.bridge_dir / "state.json").write_text(json.dumps({"claude_session_id": _SESSION_ID}))
    owned, background, other_session = pane.workers  # all on the launcher's pty
    master, slave = os.openpty()  # a pty whose master is NOT in the pane's tree
    foreign = subprocess.Popen(
        [sys.executable, "-c", "import time;time.sleep(60)"],
        stdin=slave,
        stdout=slave,
        stderr=slave,
        start_new_session=True,
    )
    os.close(slave)
    no_pty = _plain_worker()
    try:
        _registry_record(config, owned, _SESSION_ID, "interactive")
        _registry_record(config, background, _SESSION_ID, "bg")
        _registry_record(config, other_session, "another-session", "interactive")
        _registry_record(config, foreign.pid, _SESSION_ID, "interactive")
        _registry_record(config, no_pty.pid, _SESSION_ID, "interactive")

        bridge.kill_session(pane.bridge_dir, timeout_s=1.0, expected_close=True)

        assert not _alive(owned)
        assert _alive(background), "a background job shares only the session id"
        assert _alive(other_session), "a different session's worker is not ours"
        assert foreign.poll() is None, "its pty master is not in this pane"
        assert no_pty.poll() is None, "no pty link to this pane"
    finally:
        for process in (foreign, no_pty):
            process.kill()
            process.wait()
        os.close(master)


@_NEEDS_PROCFS
def test_a_detached_forwarder_does_not_authorize_killing_its_worker(
    make_pane: Callable[..., _Pane], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A forwarder that detached holds a pty for its own worker; neither is ours to end."""
    config = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    pane = make_pane("ignore", launcher=True, detached_launcher=True)
    (pane.bridge_dir / "state.json").write_text(json.dumps({"claude_session_id": _SESSION_ID}))
    forwarder, external_worker = pane.detached_forwarder
    _registry_record(config, pane.workers[0], _SESSION_ID, "interactive")
    _registry_record(config, external_worker, _SESSION_ID, "interactive")

    bridge.kill_session(pane.bridge_dir, timeout_s=1.0, expected_close=True)

    assert not _alive(pane.workers[0])  # an in-session holder's worker is retired
    assert _alive(forwarder)
    assert _alive(external_worker)


def test_plain_stop_leaves_the_fast_launcher_worker(
    make_pane: Callable[..., _Pane], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    pane = make_pane("ignore", launcher=True)
    (pane.bridge_dir / "state.json").write_text(json.dumps({"claude_session_id": _SESSION_ID}))
    _registry_record(config, pane.workers[0], _SESSION_ID, "interactive")

    bridge.kill_session(pane.bridge_dir, timeout_s=1.0)

    assert _alive(pane.workers[0])


@pytest.mark.asyncio
async def test_a_relayed_message_is_delivered_once_the_wedged_pane_is_really_gone(
    make_pane: Callable[..., _Pane], monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    The retry reaches a fresh terminal only because the reap ended the old process.

    The replacement refuses (a prompt timeout) while the old worker is alive, as
    a relaunch resuming a conversation a live process still holds does. The
    executor makes one injection per turn, and reaps only once it has kept the
    pane for ``CLAUDE_PROMPT_BUSY_KEEPS`` timeouts.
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

    for _ in range(bridge.CLAUDE_PROMPT_BUSY_KEEPS):
        kept = await turn()
        assert isinstance(kept[0], ExecutorError)
        assert kept[0].code == bridge.CLAUDE_PROMPT_BUSY_CODE
        assert _alive(pane.main)

    first = await turn()
    second = await turn()

    assert isinstance(first[0], ExecutorError) and first[0].undelivered is True
    assert not _alive(pane.main)
    assert not isinstance(second[0], ExecutorError)
    assert delivered == ["hello"]
    assert attempts == ["hello"] * (bridge.CLAUDE_PROMPT_BUSY_KEEPS + 2)


@pytest.mark.asyncio
async def test_a_replacement_that_also_times_out_fails_cleanly_without_retrying(
    make_pane: Callable[..., _Pane], monkeypatch: pytest.MonkeyPatch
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

    async def turn() -> list[object]:
        return [
            event
            async for event in executor.run_turn(
                messages=[{"role": "user", "content": "hello"}], tools=[], system_prompt=""
            )
        ]

    for _ in range(bridge.CLAUDE_PROMPT_BUSY_KEEPS):
        await turn()
        assert _alive(first_pane.main)

    for expected_pane in (first_pane, second_pane):
        current[0] = expected_pane
        events = await turn()
        assert len(events) == 1
        assert isinstance(events[0], ExecutorError) and events[0].undelivered is True
        assert not _alive(expected_pane.main)

    # one injection per turn, no inner retry loop
    assert attempts == ["hello"] * (bridge.CLAUDE_PROMPT_BUSY_KEEPS + 2)
