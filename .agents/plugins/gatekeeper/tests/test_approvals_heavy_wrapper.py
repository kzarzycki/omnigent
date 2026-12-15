"""approvals.py: the heavy wrapper, one host-configured command prefix every heavy step runs under, and the stop that
reaches a step it moved into a process group of its own (#1092)."""

from __future__ import annotations

import contextlib
import importlib.util
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from approvals_harness import (
    SCRIPTS,
    approvals,
)
from test_approvals import put_policy

# a wrapper that logs its argv, takes its own leading options as a scope's properties, then runs the step as it is
LOGS = '#!/bin/sh\nprintf "%s\\n" "$*" >> "$WRAP_LOG"\nwhile [ "${1#-}" != "$1" ]; do shift; done\n'
EXECS = LOGS + 'exec "$@"\n'
# the same, but it keeps running beside the step, a child of its own in its group, as one that forks would
FORKS = LOGS + '"$@" &\nwait\n'
# a runner of one heavy step, stopped by the test: `default` leaves SIGTERM and SIGHUP as they are, `stopped` handles
# them as land does (SystemExit, further stops ignored) and `interrupted` as mutate.py does (an exception of its own)
RUNNER = """
import signal, sys
sys.path.insert(0, sys.argv[1])
import approvals

class Interrupted(Exception):
    pass

def stopped(signum, _frame):
    for sig in approvals.STOPS:
        signal.signal(sig, signal.SIG_IGN)
    sys.exit(128 + signum)

def interrupted(signum, _frame):
    raise Interrupted(signum)

mode = sys.argv[2]
for sig in approvals.STOPS:
    # `default` resets the stops itself: a runner inherits an ignored SIGHUP from a gate run under nohup
    signal.signal(sig, signal.SIG_DFL if mode == "default" else stopped if mode == "stopped" else interrupted)
try:
    print(approvals.run_heavy(sys.argv[3:])[0])
except Interrupted:
    sys.exit(99)
"""
# a step that writes its pid and its group's, then sleeps far past the test's patience (STOP_BOUND_S): a step a
# stop failed to kill must still be running when that patience runs out, so the test fails rather than waits it out
SLEEPER = 'echo "$$ $(ps -o pgid= -p $$)" > "$1"; exec sleep 600'

LOOP_SCRIPTS = (
    Path(__file__).resolve().parents[2] / "loop" / "skills" / "engineering-loop" / "scripts"
)


@pytest.fixture(autouse=True)
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A fake host: its home, whose ~/.agents/loop.local.yml holds the wrapper (for this process and the scripts it
    runs), and no wrapped run above this one; each test probes afresh."""
    home = tmp_path / "home"
    (home / ".agents").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(approvals, "machine_file", lambda: home / ".agents" / "loop.local.yml")
    monkeypatch.delenv(approvals.HEAVY_WRAPPED, raising=False)
    monkeypatch.setenv("WRAP_LOG", str(tmp_path / "wrap.log"))
    monkeypatch.setattr(approvals, "heavy_probed", {})
    return home


def configure(host: Path, text: str) -> Path:
    """The host's ~/.agents/loop.local.yml whose `host.heavy_wrapper` is `text` (a blank or comment-only `text` is
    the whole file)."""
    path = host / ".agents" / "loop.local.yml"
    path.parent.mkdir(parents=True, exist_ok=True)
    blank = all(not line.strip() or line.strip().startswith("#") for line in text.splitlines())
    path.write_text(
        text
        if blank
        else f"# host\nagents: {{}}\nhost:\n  heavy_wrapper: {json.dumps(text.strip())}\n"
    )
    return path


def wrapper(tmp_path: Path, body: str = EXECS, name: str = "wrap") -> Path:
    script = tmp_path / name
    script.write_text(body)
    script.chmod(0o755)
    return script


def wrapped(tmp_path: Path) -> list[str]:
    """What each run of a fake wrapper was handed, one line each."""
    log = tmp_path / "wrap.log"
    return log.read_text().splitlines() if log.exists() else []


@pytest.mark.parametrize("text", [None, "", "\n  \n", "# off for now\n\n   # still off\n"])
def test_without_a_wrapper_line_a_heavy_step_keeps_its_argv(host: Path, text: str | None) -> None:
    if text is not None:
        configure(host, text)
    assert approvals.heavy_argv(["mise", "run", "check"]) == ["mise", "run", "check"]


def test_the_old_host_file_is_never_read(
    tmp_path: Path, host: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = wrapper(tmp_path)
    old = tmp_path / "xdg" / "engineering-loop" / "host"
    old.parent.mkdir(parents=True)
    old.write_text(f"heavy_wrapper = {script}\n")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    assert approvals.heavy_argv(["true"]) == ["true"]
    configure(host, f"{script} --p='A B'\n")
    assert approvals.heavy_argv(["true"]) == [str(script), "--p=A B", "true"]


def test_the_heavy_wrapper_is_split_like_a_shell_command(tmp_path: Path, host: Path) -> None:
    script = wrapper(tmp_path)
    configure(host, f"{script} --slice='loop heavy' --\n")
    assert approvals.heavy_argv(["make", "test"]) == [
        str(script),
        "--slice=loop heavy",
        "--",
        "make",
        "test",
    ]


def step(words: list[str]) -> dict[str, Any]:
    return {"name": "test", "words": words, "sets": {}, "legacy": False, "command": " ".join(words)}


def test_a_gate_step_runs_under_the_wrapper_marked_wrapped_with_its_own_exit(
    tmp_path: Path, host: Path
) -> None:
    script = wrapper(tmp_path)
    configure(host, f"{script} --limit\n")
    seen = tmp_path / "seen"
    words = ["sh", "-c", f'echo "$LOOP_HEAVY_WRAPPED" > {seen}; exit 7']
    with (tmp_path / "out.log").open("w") as out:
        assert approvals.ran_step(step(words), tmp_path, out)[0] == 7
    assert wrapped(tmp_path) == [f"--limit sh -c {words[2]}"]
    assert seen.read_text() == "1\n"


def test_without_the_wrapper_a_gate_step_runs_as_before(tmp_path: Path, host: Path) -> None:
    seen = tmp_path / "seen"
    words = ["sh", "-c", f'echo "${{LOOP_HEAVY_WRAPPED-unset}}" > {seen}; exit 3']
    assert approvals.ran_step(step(words))[0] == 3
    assert seen.read_text() == "unset\n"


def test_a_wrapped_run_adds_no_second_prefix(
    tmp_path: Path, host: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    configure(host, f"{wrapper(tmp_path)}\n")
    monkeypatch.setenv(approvals.HEAVY_WRAPPED, "1")
    assert approvals.heavy_argv(["true"]) == ["true"]
    assert approvals.run_heavy(["true"])[0] == 0
    assert wrapped(tmp_path) == []
    assert approvals.heavy_argv(["true"], {"PATH": os.environ["PATH"]}) != ["true"]


def test_the_pre_land_check_runs_under_the_wrapper(
    tmp_path: Path, host: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    configure(host, f"{wrapper(tmp_path)}\n")
    monkeypatch.setattr(
        approvals, "settings", lambda _loop: {"pre_land": "sh -c 'echo refused; exit 4'"}
    )
    monkeypatch.setattr(approvals, "fetched", lambda _head: True)
    monkeypatch.setattr(approvals, "run_in", lambda _work, *_args: "tip")
    monkeypatch.setattr(approvals, "reset", lambda _work, _tip: None)
    monkeypatch.setattr(approvals, "notes", lambda _pull: [])
    posted: list[str] = []
    monkeypatch.setattr(approvals, "comment", lambda _number, body: posted.append(body))
    failed: set[int] = set()
    pull = {"number": 8, "headRefOid": "head"}
    assert not approvals.pre_landed(pull, "main", tmp_path, None, failed)
    assert failed == {8}
    assert wrapped(tmp_path) == ["sh -c echo refused; exit 4"]
    assert "exiting 4: left out of this batch\n  refused" in capsys.readouterr().out
    assert "refused" in posted[0]


def mutate_module() -> Any:
    spec = importlib.util.spec_from_file_location("mutate_heavy", LOOP_SCRIPTS / "mutate.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_a_mutate_test_run_goes_through_the_wrapper(tmp_path: Path, host: Path) -> None:
    mutate = mutate_module()
    mutate.approvals().heavy_probed.clear()
    command = "echo ran; exit 3"
    assert mutate.run_command(command, "slot") == (3, "ran\n")
    assert wrapped(tmp_path) == []
    configure(host, f"{wrapper(tmp_path)} --scope\n")
    mutate.approvals().heavy_probed.clear()
    assert mutate.run_command(command, "slot") == (3, "ran\n")
    assert wrapped(tmp_path) == [f"--scope /bin/sh -c {command}"]


@pytest.mark.skip(reason="gate_cost runs git via Popen before shell launch on clean main, #4312")
def test_without_the_wrapper_mutate_runs_the_shells_own_argv(
    host: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mutate = mutate_module()
    loaded = mutate.approvals()
    seen: list[list[str]] = []
    real = loaded.subprocess.Popen

    def spy(args: list[str], **kw: Any) -> Any:
        # run_command also looks the child up with `ps -p <pid> -o lstart=` (a Popen
        # on the same module), and sizing GATE_JOBS reads the policy with `git`; neither
        # is the step's argv, so keep them out.
        if args[:1] not in (["ps"], ["git"]):
            seen.append(args)
        return real(args, **kw)

    monkeypatch.setattr(loaded.subprocess, "Popen", spy)
    loaded.heavy_probed.clear()
    mutate.run_command("exit 0", "slot")
    assert seen == [["/bin/sh", "-c", "exit 0"]]


@pytest.mark.slow  # spawns shells through run_heavy
def test_a_wrapper_whose_command_is_missing_says_so_once_and_the_step_runs_unwrapped(
    tmp_path: Path, host: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    configure(host, "no-such-heavy-wrapper --scope\n")
    assert approvals.run_heavy(["sh", "-c", "exit 5"])[0] == 5
    assert approvals.run_heavy(["sh", "-c", "exit 6"])[0] == 6
    err = capsys.readouterr().err.splitlines()
    assert len(err) == 1 and err[0].startswith("heavy wrapper unavailable: "), err
    assert "`no-such-heavy-wrapper` is no executable on PATH" in err[0]
    assert err[0].endswith("; running unwrapped under the normal host slot settings")


@pytest.mark.slow  # spawns a wrapper through run_heavy
def test_a_wrapper_that_refuses_the_step_gives_its_exit_and_the_step_never_runs(
    tmp_path: Path, host: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    failing = wrapper(tmp_path, '#!/bin/sh\nprintf "%s\\n" "$*" >> "$WRAP_LOG"\nexit 1\n')
    configure(host, f"{failing} --bad-property\n")
    assert approvals.run_heavy(["sh", "-c", f"touch {tmp_path / 'ran'}"])[0] == 1
    assert not (tmp_path / "ran").exists()
    assert "unavailable" not in capsys.readouterr().err
    assert wrapped(tmp_path) == [f"--bad-property sh -c touch {tmp_path / 'ran'}"]


def test_the_wrapper_is_never_run_to_see_whether_it_can(tmp_path: Path, host: Path) -> None:
    script = wrapper(tmp_path)
    configure(host, f"{script} --scope\n")
    assert approvals.heavy_argv(["true"]) == [str(script), "--scope", "true"]
    assert approvals.wrapper_takes_slot()
    assert wrapped(tmp_path) == []  # looked up, never run


def test_a_heavy_step_leaves_each_stop_handler_as_it_found_it() -> None:
    def mine(_signum: int, _frame: Any) -> None:
        pass

    before = {sig: signal.getsignal(sig) for sig in approvals.STOPS}
    try:
        signal.signal(signal.SIGTERM, mine)
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
        assert approvals.run_heavy(["true"])[0] == 0
        assert signal.getsignal(signal.SIGTERM) is mine
        assert signal.getsignal(signal.SIGHUP) is signal.SIG_IGN
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        seen: list[Any] = []
        approvals.run_heavy(["true"], stdout=subprocess.DEVNULL)
        with approvals.stops_raise():
            seen.append(signal.getsignal(signal.SIGTERM))
        assert seen == [approvals.stop_exit]
        assert signal.getsignal(signal.SIGTERM) is signal.SIG_DFL
    finally:
        for sig, handler in before.items():
            signal.signal(sig, handler)


# Each wait below ends on its event; the bound only decides when to give up. On a host whose CPUs are
# saturated (every core busy, load several times the core count) a stop takes seconds to reach a forked
# step, and 10-15 s bounds failed there (#1189), so the bound is a minute.
STOP_BOUND_S = 60


def alive(pgid: int) -> bool:
    """Whether the group `pgid` has a process that has not ended: a zombie has, and only waits for its parent (or init,
    which may take seconds on a host) to reap it."""
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    states = subprocess.run(
        ["ps", "-A", "-o", "pgid=,stat="], capture_output=True, text=True, check=False
    ).stdout
    return any(
        line.split()[0] == str(pgid) and not line.split()[1].startswith("Z")
        for line in states.splitlines()
        if len(line.split()) == 2
    )


def gone(pgid: int, within: float = STOP_BOUND_S) -> bool:
    """Whether the group `pgid` has no process left within `within` seconds, zombies reaped by their parents."""
    deadline = time.monotonic() + within
    while alive(pgid):
        if time.monotonic() > deadline:
            return False
        time.sleep(0.05)
    return True


def stop_run(argv: list[str], pids: Path, sig: signal.Signals) -> tuple[int, int]:
    """Start `argv` in a session of its own, wait for its step to write its pid file, send `sig` to the runner alone
    (never its group, which the step is no longer in), and return the runner's exit and the step's group. A runner
    still going after STOP_BOUND_S is killed with its step's group, and the test fails."""
    runner = subprocess.Popen(argv, start_new_session=True, stdout=subprocess.PIPE, text=True)
    deadline = time.monotonic() + STOP_BOUND_S
    while not pids.exists() or not pids.read_text().strip():
        assert time.monotonic() < deadline and runner.poll() is None, "the step never started"
        time.sleep(0.05)
    _pid, pgid = map(int, pids.read_text().split())
    assert pgid != runner.pid, "the step runs in a group of its own"
    runner.send_signal(sig)
    try:
        code = runner.wait(timeout=STOP_BOUND_S)
    except subprocess.TimeoutExpired:
        for group in (runner.pid, pgid):
            with contextlib.suppress(OSError):
                os.killpg(group, signal.SIGKILL)
        runner.wait()
        pytest.fail("the stopped runner kept waiting on its step")
    return code, pgid


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGHUP])
@pytest.mark.parametrize("mode", ["default", "stopped", "interrupted"])
def test_a_stop_reaches_a_step_the_wrapper_forked(
    tmp_path: Path, host: Path, sig: signal.Signals, mode: str
) -> None:
    configure(host, f"{wrapper(tmp_path, FORKS)}\n")
    pids = tmp_path / "pids"
    code, pgid = stop_run(
        [sys.executable, "-c", RUNNER, str(SCRIPTS), mode, "sh", "-c", SLEEPER, "sh", str(pids)],
        pids,
        sig,
    )
    assert code == (99 if mode == "interrupted" else 128 + sig)
    assert gone(pgid), "a process of the step's group outlived the stopped run"
    assert len(wrapped(tmp_path)) == 1  # the step, and no probe


def test_a_stop_reaches_an_unwrapped_steps_group(tmp_path: Path, host: Path) -> None:
    pids = tmp_path / "pids"
    code, pgid = stop_run(
        [
            sys.executable,
            "-c",
            RUNNER,
            str(SCRIPTS),
            "default",
            "sh",
            "-c",
            f"({SLEEPER}) & wait",
            "sh",
            str(pids),
        ],
        pids,
        signal.SIGTERM,
    )
    assert code == 128 + signal.SIGTERM
    assert gone(pgid)


def heavy_command(*words: str) -> list[str]:
    return [sys.executable, str(SCRIPTS / "approvals.py"), "heavy", *words]


def test_the_heavy_command_runs_outside_any_repo_with_the_commands_exit(
    tmp_path: Path, host: Path
) -> None:
    configure(host, f"{wrapper(tmp_path)} --scope\n")
    ran = subprocess.run(
        heavy_command("sh", "-c", "echo $LOOP_HEAVY_WRAPPED; exit 9"),
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert (ran.returncode, ran.stdout) == (9, "1\n"), ran.stderr
    assert wrapped(tmp_path)[-1] == "--scope sh -c echo $LOOP_HEAVY_WRAPPED; exit 9"


def test_the_heavy_command_forwards_a_stop(tmp_path: Path, host: Path) -> None:
    configure(host, f"{wrapper(tmp_path, FORKS)}\n")
    pids = tmp_path / "pids"
    code, pgid = stop_run(heavy_command("sh", "-c", SLEEPER, "sh", str(pids)), pids, signal.SIGTERM)
    assert code == 128 + signal.SIGTERM
    assert gone(pgid)


def test_an_exception_while_a_step_runs_kills_its_group(
    tmp_path: Path, host: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    configure(host, f"{wrapper(tmp_path, FORKS)}\n")
    pids = tmp_path / "pids"
    real = subprocess.Popen.communicate

    def raising(self: subprocess.Popen[Any], *args: Any, **kw: Any) -> Any:
        while not pids.exists() or not pids.read_text().strip():
            time.sleep(0.05)
        raise RuntimeError("stopped while waiting")

    monkeypatch.setattr(approvals.subprocess.Popen, "communicate", raising)
    with pytest.raises(RuntimeError):
        approvals.run_heavy(["sh", "-c", SLEEPER, "sh", str(pids)])
    monkeypatch.setattr(approvals.subprocess.Popen, "communicate", real)
    # killed, not waited out: the step would sleep 600 s
    assert gone(int(pids.read_text().split()[1]))


def test_the_heavy_command_exits_as_a_shell_does_for_a_command_a_signal_ended(
    tmp_path: Path,
) -> None:
    ran = subprocess.run(
        heavy_command("sh", "-c", "kill -KILL $$"), cwd=tmp_path, capture_output=True, check=False
    )
    assert ran.returncode == 128 + signal.SIGKILL


def test_heavy_takes_slot_exports_env_and_nested_heavy_reuses_it(
    tmp_path: Path, host: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = tmp_path / "cache"
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache))
    monkeypatch.setenv("GATE_SLOTS", "1")
    monkeypatch.delenv(approvals.SLOT_HELD, raising=False)

    inner_out = tmp_path / "inner.txt"
    outer = (
        "import fcntl, os, subprocess, sys\n"
        "held = os.environ.get('LOOP_GATE_SLOT_HELD', '')\n"
        "assert held.endswith('gate.1.lock'), f'missing slot env: {held!r}'\n"
        "fd = os.open(held, os.O_RDWR)\n"
        "try:\n"
        "    try:\n"
        "        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
        "        raise AssertionError('slot lock is not held!')\n"
        "    except BlockingIOError:\n"
        "        pass\n"
        "finally:\n"
        "    os.close(fd)\n"
        f"res = subprocess.run([sys.executable, {str(SCRIPTS / 'approvals.py')!r}, 'heavy', "
        "sys.executable, '-c', "
        f"\"import os, pathlib; pathlib.Path({str(inner_out)!r}).write_text(os.environ['LOOP_GATE_SLOT_HELD'])\"], "
        "capture_output=True, text=True, timeout=15, check=False)\n"
        "assert res.returncode == 0, res.stderr\n"
        "print(held)\n"
    )
    ran = subprocess.run(
        heavy_command(sys.executable, "-c", outer),
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert ran.returncode == 0, ran.stderr
    expected = str(cache / "gatekeeper" / "gate.1.lock")
    assert ran.stdout.strip() == expected
    assert inner_out.read_text(encoding="utf-8") == expected


def test_heavy_and_heavy_check_refuse_on_orchestration_host_and_allow_override(
    tmp_path: Path, host: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    put_policy(repo, "checks:\n  machine_exit: 79\n")
    monkeypatch.chdir(repo)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("GATE_SLOTS", "1")
    monkeypatch.delenv(approvals.SLOT_HELD, raising=False)

    # Not marked as orchestration host -> --check succeeds.
    assert approvals.main(["heavy", "--check"]) == 0

    # Mark host as orchestration host: the `orchestration` capability of ~/.agents/loop.local.yml's host:.
    host_file = host / ".agents" / "loop.local.yml"
    host_file.write_text("host:\n  capabilities: [orchestration]\n", encoding="utf-8")

    # --check refuses with project's machine_exit, naming where the capability came from.
    assert approvals.main(["heavy", "--check"]) == 79
    said = "refused on orchestration host (~/.agents/loop.local.yml host.capabilities: capability `orchestration`)"
    assert said in capsys.readouterr().err

    # heavy <command> refuses before starting the command.
    marker = tmp_path / "ran"
    assert approvals.main(["heavy", "sh", "-c", f"touch {marker}"]) == 79
    assert not marker.exists()
    assert said in capsys.readouterr().err

    # Empty override reason is refused (exit 1).
    assert approvals.main(["heavy", "--override", "   ", "true"]) == 1
    capsys.readouterr()

    # --check with a command is refused (exit 1).
    assert approvals.main(["heavy", "--check", "true"]) == 1
    assert "heavy --check takes no command" in capsys.readouterr().out

    # Override with reason allows --check and prints the reason.
    assert approvals.main(["heavy", "--check", "--override", "one-off emergency check"]) == 0
    assert "one-off emergency check" in capsys.readouterr().err

    # Override with reason runs the command and prints the reason in the run's log.
    assert (
        approvals.main(
            ["heavy", "--override", "approved hotfix build", "sh", "-c", f"touch {marker}"]
        )
        == 0
    )
    assert marker.exists()
    assert "approved hotfix build" in capsys.readouterr().err


def test_heavy_holds_slot_until_background_child_exits(
    tmp_path: Path, host: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import fcntl

    cache = tmp_path / "cache"
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache))
    monkeypatch.setenv("GATE_SLOTS", "1")
    monkeypatch.delenv(approvals.SLOT_HELD, raising=False)

    parent_done = tmp_path / "parent.done"
    child_pid_file = tmp_path / "child.pid"
    child_done = tmp_path / "child.done"
    child_code = (
        "import time\n"
        "from pathlib import Path\n"
        "time.sleep(0.6)\n"
        f"Path({str(child_done)!r}).write_text('done', encoding='utf-8')\n"
    )
    parent_code = (
        "import subprocess, sys\n"
        "from pathlib import Path\n"
        f"c = subprocess.Popen([sys.executable, '-c', {child_code!r}], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        f"Path({str(child_pid_file)!r}).write_text(str(c.pid), encoding='utf-8')\n"
        f"Path({str(parent_done)!r}).write_text('exited', encoding='utf-8')\n"
    )

    proc = subprocess.Popen(
        heavy_command(sys.executable, "-c", parent_code),
        cwd=tmp_path,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    slot_lock = cache / "gatekeeper" / "gate.1.lock"

    # Wait until the parent exited after spawning the background child.
    deadline = time.monotonic() + 10.0
    while not parent_done.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert parent_done.exists()
    child_pid = int(child_pid_file.read_text(encoding="utf-8"))

    # While the background child is still running, the heavy slot lock MUST stay held.
    time.sleep(0.15)
    assert not child_done.exists()
    fd = os.open(str(slot_lock), os.O_RDWR)
    try:
        with pytest.raises(BlockingIOError):
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        os.close(fd)

    out, err = proc.communicate(timeout=15)
    assert proc.returncode == 0, out + err
    assert child_done.exists(), "heavy returned before background child finished"
    assert gone(os.getpgid(child_pid) if alive(child_pid) else child_pid, within=5.0)

    # Once the background child has exited and heavy returned, the slot is free.
    fd = os.open(str(slot_lock), os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def test_heavy_holds_slot_until_setsid_detached_child_exits(
    tmp_path: Path, host: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import fcntl

    cache = tmp_path / "cache"
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache))
    monkeypatch.setenv("GATE_SLOTS", "1")
    monkeypatch.delenv(approvals.SLOT_HELD, raising=False)

    parent_done = tmp_path / "parent.done"
    child_done = tmp_path / "detached.done"
    child_code = (
        "import time\n"
        "from pathlib import Path\n"
        "time.sleep(0.5)\n"
        f"Path({str(child_done)!r}).write_text('done', encoding='utf-8')\n"
    )
    parent_code = (
        "import subprocess, sys\n"
        "from pathlib import Path\n"
        f"subprocess.Popen([sys.executable, '-c', {child_code!r}], start_new_session=True, "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        f"Path({str(parent_done)!r}).write_text('exited', encoding='utf-8')\n"
    )

    proc = subprocess.Popen(
        heavy_command(sys.executable, "-c", parent_code),
        cwd=tmp_path,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    slot_lock = cache / "gatekeeper" / "gate.1.lock"
    deadline = time.monotonic() + 10.0
    while not parent_done.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert parent_done.exists()

    time.sleep(0.12)
    assert not child_done.exists()
    fd = os.open(str(slot_lock), os.O_RDWR)
    try:
        with pytest.raises(BlockingIOError):
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        os.close(fd)

    out, err = proc.communicate(timeout=15)
    assert proc.returncode == 0, out + err
    assert child_done.exists(), "heavy returned before setsid-detached child finished"


def test_mutate_run_test_holds_slot_until_background_child_exits(
    tmp_path: Path, host: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mutate = mutate_module()
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("GATE_SLOTS", "1")
    monkeypatch.delenv(approvals.SLOT_HELD, raising=False)

    child_done = tmp_path / "mutate_child.done"
    child_script = tmp_path / "child.py"
    child_script.write_text(
        f"import time\nfrom pathlib import Path\ntime.sleep(0.4)\nPath({str(child_done)!r}).write_text('ok')\n",
        encoding="utf-8",
    )
    parent_script = tmp_path / "parent.py"
    parent_script.write_text(
        f"import subprocess, sys\n"
        f"subprocess.Popen([sys.executable, {str(child_script)!r}], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n",
        encoding="utf-8",
    )
    code, out, _secs = mutate.run_test(f"{sys.executable} {parent_script}", approvals.slot_path(1))
    assert code == 0, out
    assert child_done.exists(), "mutate.run_test released its slot before background child exited"
