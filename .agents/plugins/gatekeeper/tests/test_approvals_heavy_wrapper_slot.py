"""approvals.py: ~/.agents/loop.local.yml's `host.heavy_wrapper` in the host gate slot's place (#4239): `none` runs a
heavy step directly with no slot and no slot folder, a command prefix runs each heavy step under it with no slot, a
prefix whose command is missing leaves the slot to the gatekeeper, a busy or refusing prefix never lets its step run, a value off its form is refused naming the file, and with the
key unset the slot holds as before."""

from __future__ import annotations

import fcntl
import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from approvals_harness import SCRIPTS, approvals

# this repo's copy of the template's gate-slot, a slot taker a heavy step runs inside it
GATE_SLOT = Path(__file__).resolve().parents[2] / "scripts" / "gate-slot"
# each test marked slow starts processes of its own: `approvals.py heavy` (a Python and a step), a step through
# run_heavy, or a wrapper
CLI = pytest.mark.slow
from test_approvals_gate_steps import steps  # noqa: F401

# a wrapper that logs its argv to WRAP_LOG, takes its own leading options as a scope's properties, then runs the step
LOGS = '#!/bin/sh\nprintf "%s\\n" "$*" >> "$WRAP_LOG"\nwhile [ "${1#-}" != "$1" ]; do shift; done\nexec "$@"\n'


@pytest.fixture(autouse=True)
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A fake host: its home, whose ~/.agents/loop.local.yml a test writes (for this process and the scripts it runs),
    one heavy slot in a cache of its own, and no wrapped run above this one."""
    home = tmp_path / "home"
    (home / ".agents").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(approvals, "machine_file", lambda: home / ".agents" / "loop.local.yml")
    monkeypatch.delenv(approvals.HEAVY_WRAPPED, raising=False)
    monkeypatch.delenv(approvals.SLOT_HELD, raising=False)
    monkeypatch.delenv(approvals.LEAD_LOCK, raising=False)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("GATE_SLOTS", "1")
    monkeypatch.setenv("WRAP_LOG", str(tmp_path / "wrap.log"))
    monkeypatch.setattr(approvals, "heavy_probed", {})
    return home


def configure(host: Path, value: Any) -> None:
    """The host's ~/.agents/loop.local.yml with `host.heavy_wrapper: <value>` (as JSON, which YAML reads)."""
    (host / ".agents" / "loop.local.yml").write_text(
        f"host:\n  heavy_wrapper: {json.dumps(value)}\n"
    )


def logging_wrapper(tmp_path: Path) -> Path:
    script = tmp_path / "wrap"
    script.write_text(LOGS)
    script.chmod(0o755)
    return script


def wrapped(tmp_path: Path) -> list[str]:
    """What each run of the logging wrapper was handed, one line each."""
    log = tmp_path / "wrap.log"
    return log.read_text().splitlines() if log.exists() else []


def slot_folder(tmp_path: Path) -> Path:
    return tmp_path / "cache" / "gatekeeper"


def heavy(*words: str, timeout: float = 20) -> subprocess.CompletedProcess[str]:
    """`approvals.py heavy <words>`, the CLI a project's task runs, in a process of its own."""
    return subprocess.run(
        [sys.executable, str(SCRIPTS / "approvals.py"), "heavy", *words],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def held_elsewhere(path: str) -> subprocess.Popen[str]:
    """Another process holding `path`'s flock until its stdin closes."""
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    code = (
        "import fcntl, os, sys\n"
        "fd = os.open(sys.argv[1], os.O_WRONLY | os.O_CREAT)\n"
        "fcntl.flock(fd, fcntl.LOCK_EX)\n"
        "print('held', flush=True)\n"
        "sys.stdin.read()\n"
    )
    holder = subprocess.Popen(
        [sys.executable, "-c", code, path], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    )
    assert holder.stdout is not None and holder.stdout.readline() == "held\n"
    return holder


def locked(path: str) -> bool:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)
    return False


@CLI
def test_none_runs_a_heavy_step_directly_with_no_slot_and_no_slot_folder(
    tmp_path: Path, host: Path
) -> None:
    configure(host, "none")
    assert approvals.heavy_wrapper() == []
    assert (approvals.gate_slots(), approvals.slots_off()) == (0, True)
    assert "host.heavy_wrapper" in approvals.slot_plan()[1]
    with approvals.heavy_slot("unit") as (path, waited):
        assert (path, waited) == ("", 0)
        assert approvals.heavy_argv(["mise", "run", "test"]) == ["mise", "run", "test"]
        assert approvals.run_heavy(["sh", "-c", 'test -z "$LOOP_HEAVY_WRAPPED"; exit $?'])[0] == 0
    assert not slot_folder(tmp_path).exists()


@CLI
def test_none_through_the_heavy_command_runs_while_another_process_holds_the_slot(
    tmp_path: Path, host: Path
) -> None:
    configure(host, "none")
    ran = heavy("sh", "-c", 'echo "[$LOOP_GATE_SLOT_HELD]"; exit 4')
    assert (ran.returncode, ran.stdout) == (4, "[]\n"), ran.stderr
    assert not slot_folder(tmp_path).exists()
    holder = held_elsewhere(approvals.slot_path(1))
    try:
        ran = heavy("sh", "-c", "exit 0", timeout=10)
        assert ran.returncode == 0 and "waiting" not in ran.stderr, ran.stderr
    finally:
        holder.communicate("")


def test_none_still_takes_the_leads_heavy_lock(
    tmp_path: Path, host: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    configure(host, "none")
    lead = tmp_path / "locks" / "heavy-lead.lock"
    monkeypatch.setenv(approvals.LEAD_LOCK, str(lead))
    with approvals.heavy_slot("unit") as (path, _):
        assert path == "" and locked(str(lead))
    assert not locked(str(lead)) and not slot_folder(tmp_path).exists()


@CLI
def test_a_wrapper_runs_the_heavy_command_under_it_in_the_slots_place(
    tmp_path: Path, host: Path
) -> None:
    script = logging_wrapper(tmp_path)
    configure(host, f"{script} --scope --p='Memory Max=6G'")
    holder = held_elsewhere(approvals.slot_path(1))
    try:
        ran = heavy(
            "sh", "-c", 'echo "[$LOOP_GATE_SLOT_HELD] $LOOP_HEAVY_WRAPPED"; exit 5', timeout=10
        )
    finally:
        holder.communicate("")
    assert (ran.returncode, ran.stdout) == (5, "[] 1\n"), ran.stderr
    assert "waiting" not in ran.stderr
    assert wrapped(tmp_path) == [
        '--scope --p=Memory Max=6G sh -c echo "[$LOOP_GATE_SLOT_HELD] $LOOP_HEAVY_WRAPPED"; exit 5'
    ]


def test_a_wrapper_takes_no_slot_and_makes_no_slot_folder(tmp_path: Path, host: Path) -> None:
    configure(host, f"{logging_wrapper(tmp_path)} --")
    assert approvals.take_slot() == (None, "")
    assert approvals.slots_off() and approvals.gate_slots() == 0
    assert not slot_folder(tmp_path).exists()


@CLI
def test_local_ci_runs_each_gate_step_under_its_own_wrapper_call(
    tmp_path: Path, host: Path, steps: dict[str, Any]
) -> None:
    configure(host, str(logging_wrapper(tmp_path)))
    assert approvals.main(["local-ci", "--record"]) == 0
    assert steps["ran"]() == ["lint", "unit", "apple"]
    assert wrapped(tmp_path) == [steps["commands"][name] for name in ("lint", "unit", "apple")]
    assert not slot_folder(tmp_path).exists()


@pytest.mark.parametrize(
    "value",
    [
        "wrap --p='unclosed",
        "   ",
        "\u00a0",
        5,
        ["nice", "-n", "10"],
        None,
        "''",
        "'' --flag",
        "\x00",
        "nice\x00",
    ],
)
def test_a_wrapper_off_its_form_is_refused_naming_the_file_and_runs_nothing(
    tmp_path: Path, host: Path, value: Any
) -> None:
    configure(host, value)
    with pytest.raises(approvals.WrapperRefused) as refused:
        approvals.run_heavy(["sh", "-c", f"touch {tmp_path / 'ran'}"])
    assert "loop.local.yml" in str(refused.value) and "host.heavy_wrapper" in str(refused.value)
    with pytest.raises(approvals.Refused):
        approvals.take_slot()
    assert not (tmp_path / "ran").exists() and not slot_folder(tmp_path).exists()


@CLI
@pytest.mark.parametrize("value", ["wrap --p='unclosed", "'' --flag", None])
def test_the_heavy_command_refuses_a_wrapper_off_its_form_and_runs_nothing(
    tmp_path: Path, host: Path, value: Any
) -> None:
    configure(host, value)
    ran = heavy("sh", "-c", f"touch {tmp_path / 'ran'}")
    assert ran.returncode == 1 and "loop.local.yml's `host.heavy_wrapper`" in ran.stderr, ran.stderr
    assert not (tmp_path / "ran").exists()


@CLI
@pytest.mark.parametrize("mode", ["none", "prefix", "unset"])
def test_gate_slot_inside_a_heavy_step_takes_a_slot_only_where_the_gatekeeper_does(
    tmp_path: Path, host: Path, mode: str
) -> None:
    """`approvals.py heavy scripts/gate-slot <cmd>`: under `none` or a prefix that runs, the step carries
    `GATE_SLOTS=off`, so gate-slot takes no lock and makes no folder; unset, gate-slot finds the gatekeeper's slot in
    its own folder and holds it for the command instead of taking a second one."""
    if mode == "none":
        configure(host, "none")
    elif mode == "prefix":
        configure(host, "env --")
    ran = heavy(str(GATE_SLOT), "sh", "-c", 'echo "[$GATE_SLOTS] [$LOOP_GATE_SLOT_HELD]"; exit 7')
    cache = tmp_path / "cache"
    made = sorted(path.name for path in cache.iterdir()) if cache.exists() else []
    assert ran.returncode == 7, ran.stderr
    if mode == "unset":
        assert ran.stdout == f"[1] [{slot_folder(tmp_path) / 'gate.1.lock'}]\n"
        assert made == ["gatekeeper"]
    else:
        assert ran.stdout == "[off] []\n"
        assert "gatekeeper" not in made and "engineering-loop" not in made, made


@CLI
def test_gate_slot_alone_takes_its_slot_in_the_gatekeepers_folder(tmp_path: Path) -> None:
    ran = subprocess.run(
        [str(GATE_SLOT), "sh", "-c", 'echo "$LOOP_GATE_SLOT_HELD"'],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert (ran.returncode, ran.stdout) == (0, f"{slot_folder(tmp_path) / 'gate.1.lock'}\n"), (
        ran.stderr
    )


def test_a_wrapper_off_its_form_is_named_though_another_key_is_off_its_form_too(
    host: Path,
) -> None:
    (host / ".agents" / "loop.local.yml").write_text(
        'host:\n  bogus: 1\n  heavy_wrapper: "wrap \'unclosed"\n'
    )
    with pytest.raises(approvals.WrapperRefused, match="host.heavy_wrapper"):
        approvals.heavy_wrapper()


def test_another_key_off_its_form_reads_as_no_wrapper_and_keeps_the_slot(
    host: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (host / ".agents" / "loop.local.yml").write_text("host:\n  bogus: 1\n  heavy_wrapper: none\n")
    assert approvals.heavy_wrapper() is None
    assert "read as no host settings" in capsys.readouterr().err
    assert approvals.gate_slots() == 1


@CLI
def test_a_wrapper_that_cant_run_leaves_the_slot_to_the_gatekeeper(
    tmp_path: Path, host: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    configure(host, "no-such-heavy-wrapper --scope")
    assert not approvals.slots_off() and approvals.gate_slots() == 1
    with approvals.heavy_slot("unit") as (path, _):
        assert path == approvals.slot_path(1) and locked(path)
        assert approvals.run_heavy(["sh", "-c", "exit 6"])[0] == 6
    err = capsys.readouterr().err
    assert err.count("heavy wrapper unavailable:") == 1 and "normal host slot settings" in err


@pytest.mark.parametrize("text", [None, "host:\n  name: build-1\n"])
def test_unset_keeps_the_host_slot_as_before(tmp_path: Path, host: Path, text: str | None) -> None:
    if text is not None:
        (host / ".agents" / "loop.local.yml").write_text(text)
    assert approvals.heavy_wrapper() is None and not approvals.slots_off()
    with approvals.heavy_slot("unit") as (path, _):
        assert path == str(slot_folder(tmp_path) / "gate.1.lock") and locked(path)
        assert approvals.heavy_argv(["true"]) == ["true"]


def test_gate_slots_off_still_turns_the_slot_off_with_the_key_unset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GATE_SLOTS", "off")
    assert approvals.take_slot() == (None, "")
    assert not slot_folder(tmp_path).exists()


def test_the_slot_folder_names_the_gatekeeper_not_the_loop(tmp_path: Path) -> None:
    assert approvals.slot_path(2) == str(slot_folder(tmp_path) / "gate.2.lock")
    agent = (
        Path(__file__).resolve().parents[2]
        / "omnigent/skills/omnigent-agents/scripts/omnigent_agent.py"
    )
    assert f'GATE_SLOT_FOLDER = "{approvals.SLOT_FOLDER}"' in agent.read_text()


# a wrapper holding one exclusive lock for the whole step, as a host's own one-slot runner does: it logs its argv, then
# runs the step while it holds WRAP_LOCK, so a second call of it from inside the step would wait forever
EXCLUSIVE = """#!{python}
import fcntl, os, subprocess, sys
open(os.environ["WRAP_LOG"], "a").write(" ".join(sys.argv[1:]) + "\\n")
fd = os.open(os.environ["WRAP_LOCK"], os.O_WRONLY | os.O_CREAT)
try:
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    if os.environ.get("WRAP_WAITING"):  # a FIFO the test reads: the wrapper has reached the busy lock
        open(os.environ["WRAP_WAITING"], "w").write("waiting\\n")
    fcntl.flock(fd, fcntl.LOCK_EX)
sys.exit(subprocess.run(sys.argv[1:]).returncode)
"""


@CLI
def test_a_heavy_call_inside_a_wrapped_step_never_runs_the_wrapper_again(
    tmp_path: Path, host: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = tmp_path / "exclusive"
    script.write_text(EXCLUSIVE.format(python=sys.executable))
    script.chmod(0o755)
    monkeypatch.setenv("WRAP_LOCK", str(tmp_path / "wrap.lock"))
    configure(host, str(script))
    inner = [sys.executable, str(SCRIPTS / "approvals.py"), "heavy", "echo", "ran"]
    ran = heavy(*inner, timeout=60)
    assert (ran.returncode, ran.stdout) == (0, "ran\n"), ran.stderr
    # the outer step alone; nothing from the heavy call inside the step
    assert (tmp_path / "wrap.log").read_text().splitlines() == [" ".join(inner)]
    assert not slot_folder(tmp_path).exists()


@CLI
def test_heavy_plan_runs_nothing_not_even_the_wrapper(tmp_path: Path, host: Path) -> None:
    configure(host, f"{logging_wrapper(tmp_path)} --scope")
    ran = subprocess.run(
        [sys.executable, str(SCRIPTS / "approvals.py"), "heavy", "--plan"],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert ran.returncode == 0 and ran.stdout.startswith("slots 0: "), ran.stdout + ran.stderr
    assert "host.heavy_wrapper" in ran.stdout
    assert not (tmp_path / "wrap.log").exists()


def test_heavy_plan_under_none_names_the_wrapper(host: Path) -> None:
    configure(host, "none")
    count, line = approvals.slot_plan()
    assert count == 0 and "host.heavy_wrapper" in line


@CLI
def test_a_step_whose_environment_says_wrapped_runs_with_no_probe_and_no_slot(
    tmp_path: Path, host: Path
) -> None:
    """run_heavy reads LOOP_HEAVY_WRAPPED from the step's environment, as a caller that hands one does: the prefix is
    not run, and the step still carries GATE_SLOTS=off."""
    configure(host, f"{logging_wrapper(tmp_path)} --scope")
    env = {**os.environ, approvals.HEAVY_WRAPPED: "1"}
    code, out = approvals.run_heavy(
        ["sh", "-c", 'echo "$GATE_SLOTS"'], env=env, stdout=subprocess.PIPE, text=True
    )
    assert (code, out) == (0, "off\n")
    assert not (tmp_path / "wrap.log").exists()


# a wrapper holding one exclusive lock (WRAP_LOCK) for its step, as `flock -n <lock>` does: a busy lock exits 1, never
# running the step
NONBLOCKING = """#!{python}
import fcntl, os, subprocess, sys
open(os.environ["WRAP_LOG"], "a").write(" ".join(sys.argv[1:]) + "\\n")
fd = os.open(os.environ["WRAP_LOCK"], os.O_WRONLY | os.O_CREAT)
try:
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    sys.exit(1)
sys.exit(subprocess.run(sys.argv[1:]).returncode)
"""


def lock_wrapper(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str) -> Path:
    script = tmp_path / "locking"
    script.write_text(body.format(python=sys.executable))
    script.chmod(0o755)
    monkeypatch.setenv("WRAP_LOCK", str(tmp_path / "wrap.lock"))
    return script


@CLI
@pytest.mark.parametrize("gate_slots", ["1", "off"])
def test_a_busy_wrapper_never_lets_its_step_run(
    tmp_path: Path, host: Path, monkeypatch: pytest.MonkeyPatch, gate_slots: str
) -> None:
    monkeypatch.setenv("GATE_SLOTS", gate_slots)
    configure(host, str(lock_wrapper(tmp_path, monkeypatch, NONBLOCKING)))
    holder = held_elsewhere(str(tmp_path / "wrap.lock"))
    try:
        ran = heavy("sh", "-c", f"touch {tmp_path / 'ran'}")
    finally:
        holder.communicate("")
    assert ran.returncode == 1, ran.stderr
    assert not (tmp_path / "ran").exists() and "unavailable" not in ran.stderr
    assert not slot_folder(tmp_path).exists()


@CLI
def test_a_blocking_wrapper_holds_its_step_until_the_lock_frees(
    tmp_path: Path, host: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    configure(host, str(lock_wrapper(tmp_path, monkeypatch, EXCLUSIVE)))
    waiting = tmp_path / "waiting"
    os.mkfifo(waiting)
    monkeypatch.setenv("WRAP_WAITING", str(waiting))
    holder = held_elsewhere(str(tmp_path / "wrap.lock"))
    step = subprocess.Popen(
        [
            sys.executable,
            str(SCRIPTS / "approvals.py"),
            "heavy",
            "sh",
            "-c",
            f"touch {tmp_path / 'ran'}",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        # opening the FIFO blocks until the wrapper, past its failed try of the lock, writes to it
        assert waiting.read_text() == "waiting\n"
        assert not (tmp_path / "ran").exists()
    finally:
        holder.communicate("")
    _, err = step.communicate(timeout=30)
    assert step.returncode == 0 and (tmp_path / "ran").exists(), err


@CLI
def test_a_free_wrapper_runs_its_step_with_no_slot(
    tmp_path: Path, host: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    configure(host, str(lock_wrapper(tmp_path, monkeypatch, NONBLOCKING)))
    ran = heavy("sh", "-c", 'echo "[$GATE_SLOTS] [$LOOP_GATE_SLOT_HELD]"; exit 3')
    assert (ran.returncode, ran.stdout) == (3, "[off] []\n"), ran.stderr
    assert not slot_folder(tmp_path).exists()


@CLI
def test_a_missing_wrapper_falls_back_to_the_host_slot(tmp_path: Path, host: Path) -> None:
    configure(host, "no-such-binary-xyz --scope")
    ran = heavy("sh", "-c", 'echo "$LOOP_GATE_SLOT_HELD"')
    assert ran.returncode == 0, ran.stderr
    assert ran.stdout == f"{slot_folder(tmp_path) / 'gate.1.lock'}\n"
    assert "heavy wrapper unavailable: `no-such-binary-xyz` is no executable on PATH" in ran.stderr


@CLI
def test_a_wrapper_that_cant_be_started_is_refused_and_its_step_never_runs(
    tmp_path: Path, host: Path
) -> None:
    script = tmp_path / "noexec"
    script.write_text("echo no interpreter line\n")  # executable, but exec refuses it (ENOEXEC)
    script.chmod(0o755)
    configure(host, f"{script} --scope")
    ran = heavy("sh", "-c", f"touch {tmp_path / 'ran'}")
    said = ran.stdout + ran.stderr  # the heavy verb prints a refusal as its outcome
    assert ran.returncode == 1 and "host.heavy_wrapper" in said and "can't be started" in said
    assert "did not run" in said and not (tmp_path / "ran").exists()
    assert not slot_folder(tmp_path).exists()


@CLI
@pytest.mark.parametrize("setting", ["none", "env --"])
def test_gate_slot_under_a_wrapper_still_exports_gate_jobs(
    tmp_path: Path, host: Path, monkeypatch: pytest.MonkeyPatch, setting: str
) -> None:
    """A gate command `approvals.py heavy scripts/gate-slot pytest -n "$GATE_JOBS"` under `none` or a prefix: the step
    carries GATE_SLOTS=off, so gate-slot takes no lock and makes no folder, yet still exports a positive GATE_JOBS."""
    monkeypatch.delenv("GATE_JOBS", raising=False)
    configure(host, setting)
    ran = heavy(str(GATE_SLOT), "sh", "-c", 'echo "$GATE_JOBS [$LOOP_GATE_SLOT_HELD]"')
    assert ran.returncode == 0, ran.stderr
    jobs, held = ran.stdout.split()
    assert jobs.isdigit() and int(jobs) >= 1 and held == "[]", ran.stdout
    assert not slot_folder(tmp_path).exists()


# every optional host key but the wrapper left with no value, which loop_config.py reads as unset
BLANK_SIBLINGS = (
    "  name:\n  capabilities:\n  placement:\n  max_load: null\n  min_available_mb: null\n"
    "  max_swap_used_mb: ~\n  load_wait_seconds:\n"
)


@CLI
@pytest.mark.parametrize("gate_slots", ["1", "off"])
def test_blank_sibling_keys_leave_the_wrapper_in_charge(
    tmp_path: Path, host: Path, monkeypatch: pytest.MonkeyPatch, gate_slots: str
) -> None:
    monkeypatch.setenv("GATE_SLOTS", gate_slots)
    (host / ".agents" / "loop.local.yml").write_text(
        f"host:\n{BLANK_SIBLINGS}  heavy_wrapper: \"sh -c 'exit 19' --\"\n"
    )
    ran = heavy("sh", "-c", f"touch {tmp_path / 'ran'}")
    assert ran.returncode == 19, ran.stdout + ran.stderr
    assert not (tmp_path / "ran").exists() and not slot_folder(tmp_path).exists()
    assert "read as no host settings" not in ran.stderr


@CLI
def test_blank_sibling_keys_keep_none_slotless(tmp_path: Path, host: Path) -> None:
    (host / ".agents" / "loop.local.yml").write_text(
        f"host:\n{BLANK_SIBLINGS}  heavy_wrapper: none\n"
    )
    holder = held_elsewhere(approvals.slot_path(1))
    try:
        ran = heavy("sh", "-c", 'echo "[$LOOP_GATE_SLOT_HELD]"', timeout=10)
    finally:
        holder.communicate("")
    assert (ran.returncode, ran.stdout) == (0, "[]\n"), ran.stderr
    assert "read as no host settings" not in ran.stderr


def test_a_blank_sibling_key_reads_as_unset(host: Path) -> None:
    (host / ".agents" / "loop.local.yml").write_text(
        f"host:\n{BLANK_SIBLINGS}  heavy_wrapper: none\n"
    )
    assert approvals.machine_host() == {"heavy_wrapper": "none"}


@CLI
@pytest.mark.parametrize("second", ['"wrap \'unclosed"', "false"])
def test_heavy_wrapper_set_twice_is_refused_and_the_step_never_runs(
    tmp_path: Path, host: Path, second: str
) -> None:
    (host / ".agents" / "loop.local.yml").write_text(
        f"host:\n  heavy_wrapper: none\n  heavy_wrapper: {second}\n"
    )
    with pytest.raises(approvals.WrapperRefused, match="host.heavy_wrapper"):
        approvals.heavy_wrapper()
    ran = heavy("sh", "-c", f"touch {tmp_path / 'ran'}")
    said = ran.stdout + ran.stderr
    assert ran.returncode == 1 and "host.heavy_wrapper` is set twice" in said, said
    assert not (tmp_path / "ran").exists()


@CLI
def test_a_clean_env_wrapper_forwarding_control_vars_keeps_nested_heavy_and_gate_slot_slotless(
    tmp_path: Path, host: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Documented clean-environment pattern: `env -i` forwarding LOOP_HEAVY_WRAPPED=1 and GATE_SLOTS=off lets a nested
    `approvals.py heavy` run without deadlocking on the parent's exclusive lock, and lets a nested `scripts/gate-slot`
    export positive GATE_JOBS without taking a slot or creating a slot folder."""
    locker = lock_wrapper(tmp_path, monkeypatch, NONBLOCKING)
    wrapper = (
        f"{shlex.quote(str(locker))} env -i PATH={shlex.quote(os.environ['PATH'])} "
        f"HOME={shlex.quote(str(host))} XDG_CACHE_HOME={shlex.quote(str(tmp_path / 'cache'))} "
        "LOOP_HEAVY_WRAPPED=1 GATE_SLOTS=off"
    )
    configure(host, wrapper)
    nested_heavy = heavy(
        sys.executable,
        str(SCRIPTS / "approvals.py"),
        "heavy",
        "sh",
        "-c",
        'echo "nested-ok [$LOOP_HEAVY_WRAPPED] [$GATE_SLOTS]"',
    )
    assert nested_heavy.returncode == 0, nested_heavy.stdout + nested_heavy.stderr
    assert nested_heavy.stdout == "nested-ok [1] [off]\n"

    nested_slot = heavy(
        str(GATE_SLOT),
        "sh",
        "-c",
        'echo "jobs=$GATE_JOBS held=[$LOOP_GATE_SLOT_HELD] slots=[$GATE_SLOTS]"',
    )
    assert nested_slot.returncode == 0, nested_slot.stdout + nested_slot.stderr
    parts = dict(token.split("=", 1) for token in nested_slot.stdout.strip().split())
    assert int(parts["jobs"]) >= 1
    assert parts["held"] == "[]" and parts["slots"] == "[off]"
    assert not slot_folder(tmp_path).exists()
    # Both outer heavy calls entered the wrapper once; neither nested call re-entered it
    assert len(wrapped(tmp_path)) == 2


@CLI
@pytest.mark.parametrize("capabilities", [None, ["orchestration"]])
@pytest.mark.parametrize("bad_value", ['"wrap \'unclosed"', "null"])
def test_heavy_check_refuses_malformed_heavy_wrapper_even_on_orchestration_host(
    host: Path, capabilities: list[str] | None, bad_value: str
) -> None:
    caps_line = f"  capabilities: {json.dumps(capabilities)}\n" if capabilities else ""
    (host / ".agents" / "loop.local.yml").write_text(
        f"host:\n{caps_line}  heavy_wrapper: {bad_value}\n"
    )
    ran = heavy("--check")
    said = ran.stdout + ran.stderr
    assert ran.returncode == 1 and "loop.local.yml's `host.heavy_wrapper`" in said, said


@CLI
@pytest.mark.parametrize("mode", ["env --", "none", None])
def test_orchestration_override_carries_into_nested_heavy_under_every_wrapper_mode(
    host: Path, mode: str | None
) -> None:
    wrapper_line = f"  heavy_wrapper: {json.dumps(mode)}\n" if mode is not None else ""
    (host / ".agents" / "loop.local.yml").write_text(
        f"host:\n  capabilities: [orchestration]\n{wrapper_line}"
    )
    # Direct standalone call without --override is still refused with machine_exit (78)
    direct = heavy("true")
    assert direct.returncode == 78, direct.stdout + direct.stderr
    # Outer --override admits both itself and a nested `approvals.py heavy`
    nested = heavy(
        "--override",
        "one-off",
        sys.executable,
        str(SCRIPTS / "approvals.py"),
        "heavy",
        "sh",
        "-c",
        "echo nested-admitted",
    )
    assert nested.returncode == 0, nested.stdout + nested.stderr
    assert nested.stdout == "nested-admitted\n"


@CLI
@pytest.mark.parametrize("gate_slots", ["1", "off"])
def test_clean_env_forwarding_wrapper_preserves_orchestration_override_and_keeps_direct_refused(
    tmp_path: Path, host: Path, monkeypatch: pytest.MonkeyPatch, gate_slots: str
) -> None:
    """Documented clean-environment forwarding script: strips unrelated env vars via `env -i`, forwards
    LOOP_HEAVY_WRAPPED, GATE_SLOTS, and inherited LOOP_HEAVY_ADMITTED, keeps direct orchestration calls refused (78),
    and lets an outer `--override` carry into nested `approvals.py heavy` and `scripts/gate-slot` without re-entering
    the lock or taking a built-in slot."""
    monkeypatch.setenv("GATE_SLOTS", gate_slots)
    locker = lock_wrapper(tmp_path, monkeypatch, NONBLOCKING)
    clean_forward = tmp_path / "clean-forward.sh"
    clean_forward.write_text(
        "#!/bin/sh\n"
        f"exec env -i PATH={shlex.quote(os.environ['PATH'])} "
        f"HOME={shlex.quote(str(host))} "
        f"XDG_CACHE_HOME={shlex.quote(str(tmp_path / 'cache'))} "
        '${LOOP_HEAVY_WRAPPED:+"LOOP_HEAVY_WRAPPED=$LOOP_HEAVY_WRAPPED"} '
        '${GATE_SLOTS:+"GATE_SLOTS=$GATE_SLOTS"} '
        '${LOOP_HEAVY_ADMITTED:+"LOOP_HEAVY_ADMITTED=$LOOP_HEAVY_ADMITTED"} '
        '"$@"\n'
    )
    clean_forward.chmod(0o755)
    wrapper = f"{shlex.quote(str(locker))} {shlex.quote(str(clean_forward))}"
    (host / ".agents" / "loop.local.yml").write_text(
        f"host:\n  capabilities: [orchestration]\n  heavy_wrapper: {json.dumps(wrapper)}\n"
    )
    direct = heavy("true")
    assert direct.returncode == 78, direct.stdout + direct.stderr
    assert wrapped(tmp_path) == []

    nested = heavy(
        "--override",
        "one-off",
        sys.executable,
        str(SCRIPTS / "approvals.py"),
        "heavy",
        str(GATE_SLOT),
        "sh",
        "-c",
        'echo "RAN [$LOOP_HEAVY_WRAPPED] [$GATE_SLOTS] [$LOOP_GATE_SLOT_HELD]"',
    )
    assert nested.returncode == 0, nested.stdout + nested.stderr
    assert nested.stdout == "RAN [1] [off] []\n"
    assert len(wrapped(tmp_path)) == 1
    assert not slot_folder(tmp_path).exists()


@CLI
def test_gate_slot_with_slots_off_works_without_home_or_xdg_cache_home(
    tmp_path: Path, host: Path
) -> None:
    """Under `env -i PATH=... GATE_SLOTS=off` (no HOME, no XDG_CACHE_HOME), both standalone `scripts/gate-slot` and a
    nested `scripts/gate-slot` under `approvals.py heavy` succeed without failing on `HOME: unbound variable`."""
    standalone = subprocess.run(
        [
            str(GATE_SLOT),
            "sh",
            "-c",
            'echo "jobs=$GATE_JOBS held=[$LOOP_GATE_SLOT_HELD]"',
        ],
        env={"PATH": os.environ["PATH"], "GATE_SLOTS": "off"},
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert standalone.returncode == 0, standalone.stdout + standalone.stderr
    parts = dict(token.split("=", 1) for token in standalone.stdout.strip().split())
    assert int(parts["jobs"]) >= 1 and parts["held"] == "[]"

    wrapper = f"env -i PATH={shlex.quote(os.environ['PATH'])} LOOP_HEAVY_WRAPPED=1 GATE_SLOTS=off"
    configure(host, wrapper)
    nested = heavy(
        str(GATE_SLOT),
        "sh",
        "-c",
        'echo "jobs=$GATE_JOBS held=[$LOOP_GATE_SLOT_HELD]"',
    )
    assert nested.returncode == 0, nested.stdout + nested.stderr
    nparts = dict(token.split("=", 1) for token in nested.stdout.strip().split())
    assert int(nparts["jobs"]) >= 1 and nparts["held"] == "[]"
    assert not slot_folder(tmp_path).exists()


@pytest.mark.slow  # spawns subprocesses via ran_step
def test_ran_step_pins_wrapper_decision_across_beat_config_edits(
    tmp_path: Path, host: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pass 16 F1: editing `~/.agents/loop.local.yml` during a gate beat between `heavy_slot` admission and
    `run_heavy` launch never lets a step skip both the host slot and the wrapper (nor double-throttle)."""
    monkeypatch.setenv("GATE_SLOTS", "1")
    cfg = host / ".agents" / "loop.local.yml"
    refuse = tmp_path / "refuse.sh"
    refuse.write_text("#!/bin/sh\nexit 19\n")
    refuse.chmod(0o755)
    marker = tmp_path / "step-ran"
    out_file = tmp_path / "step.out"
    step = {
        "name": "check",
        "command": "sh -c ...",
        "words": [
            "sh",
            "-c",
            f'printf "held=[%s] wrapped=[%s]\\n" "$LOOP_GATE_SLOT_HELD" "$LOOP_HEAVY_WRAPPED" > {shlex.quote(str(marker))}',
        ],
        "sets": {},
        "legacy": False,
    }

    # Transition 1: wrapper configured at admission -> removed during beat() before launch.
    # The pinned refusing wrapper must still run (never unprotected `held=[] wrapped=[]`).
    configure(host, str(refuse))

    def remove_wrapper() -> None:
        tmp = cfg.with_suffix(".tmp")
        tmp.write_text("host: {}\n")
        tmp.replace(cfg)

    with out_file.open("w") as handle:
        code, _secs, _waited = approvals.ran_step(
            step, cwd=tmp_path, out=handle, beat=remove_wrapper
        )
    assert code == 19
    assert not marker.exists(), f"step bypassed both slot and wrapper: {marker.read_text()}"

    # Subsequent step reads the updated config (unset) and takes gate.1.lock.
    with out_file.open("w") as handle:
        code, _secs, _waited = approvals.ran_step(step, cwd=tmp_path, out=handle)
    assert code == 0
    assert "gate.1.lock" in marker.read_text() and "wrapped=[]" in marker.read_text()
    marker.unlink()

    # Transition 2: wrapper unset at admission (gate.1.lock held) -> refusing wrapper added during beat().
    # The already-admitted step keeps running unwrapped under its held gate.1.lock; the next step uses the wrapper.
    def add_wrapper() -> None:
        tmp = cfg.with_suffix(".tmp")
        tmp.write_text(f"host:\n  heavy_wrapper: {json.dumps(str(refuse))}\n")
        tmp.replace(cfg)

    with out_file.open("w") as handle:
        code, _secs, _waited = approvals.ran_step(step, cwd=tmp_path, out=handle, beat=add_wrapper)
    assert code == 0
    assert "gate.1.lock" in marker.read_text() and "wrapped=[]" in marker.read_text()
    marker.unlink()

    with out_file.open("w") as handle:
        code, _secs, _waited = approvals.ran_step(step, cwd=tmp_path, out=handle)
    assert code == 19
    assert not marker.exists()


@pytest.mark.slow  # spawns real git + approvals.py local-ci --record
def test_local_ci_record_pins_wrapper_when_config_changes_during_gate_beat(
    tmp_path: Path, host: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pass 16 F1 end-to-end CLI repro: atomically removing `host.heavy_wrapper` during `local-ci --record`'s
    gate-event push beat must not let the gate step run unwrapped or record a pass."""
    origin = tmp_path / "origin.git"
    repo = tmp_path / "repo"
    subprocess.run(
        ["git", "init", "--bare", "-b", "main", str(origin)], check=True, capture_output=True
    )
    subprocess.run(["git", "clone", str(origin), str(repo)], check=True, capture_output=True)
    for key, val in (("user.name", "Test"), ("user.email", "test@example.com")):
        subprocess.run(["git", "-C", str(repo), "config", key, val], check=True)
    marker = tmp_path / "ran-unprotected"
    (repo / ".gatekeeper.yml").write_text(
        f"checks:\n  gate: sh -c 'touch {shlex.quote(str(marker))}'\n"
    )
    subprocess.run(["git", "-C", str(repo), "add", ".gatekeeper.yml"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True
    )
    subprocess.run(
        ["git", "-C", str(repo), "push", "-u", "origin", "main"], check=True, capture_output=True
    )

    refuse = tmp_path / "refuse.sh"
    refuse.write_text("#!/bin/sh\nexit 19\n")
    refuse.chmod(0o755)
    configure(host, str(refuse))

    cfg = host / ".agents" / "loop.local.yml"
    counter = tmp_path / "push-count"
    switched = tmp_path / "switched"
    real_git = shutil.which("git")
    assert real_git
    shim_dir = tmp_path / "git-shim"
    shim_dir.mkdir()
    # Push 1 is the pre-admission gate event (before heavy_slot); push 2 is ran_step's beat() AFTER heavy_slot
    # admitted the step under the wrapper and BEFORE run_heavy launches it.
    (shim_dir / "git").write_text(
        "#!/bin/sh\n"
        'case " $* " in\n'
        '  *" push "*)\n'
        f"    n=$(cat {shlex.quote(str(counter))} 2>/dev/null || echo 0)\n"
        "    n=$((n + 1))\n"
        f'    printf "%s" "$n" > {shlex.quote(str(counter))}\n'
        '    if [ "$n" -eq 2 ]; then\n'
        f'      printf "host: {{}}\\n" > {shlex.quote(str(cfg))}.tmp\n'
        f"      mv {shlex.quote(str(cfg))}.tmp {shlex.quote(str(cfg))}\n"
        f"      : > {shlex.quote(str(switched))}\n"
        "    fi\n"
        "    ;;\n"
        "esac\n"
        f'exec {shlex.quote(real_git)} "$@"\n'
    )
    (shim_dir / "git").chmod(0o755)

    env = {
        **os.environ,
        "PATH": f"{shim_dir}:{os.environ['PATH']}",
        "GATE_SLOTS": "1",
    }
    env.pop("LOOP_GATE_SLOT_HELD", None)
    env.pop("LOOP_HEAVY_WRAPPED", None)
    env.pop("LOOP_HEAVY_ADMITTED", None)
    ran = subprocess.run(
        [sys.executable, str(SCRIPTS / "approvals.py"), "local-ci", "--record"],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert ran.returncode != 0, ran.stdout + ran.stderr
    assert switched.exists(), "git shim never observed the gate-event beat push"
    assert not marker.exists(), "step ran unprotected after config edit during beat"
    refs = subprocess.run(
        ["git", "-C", str(origin), "for-each-ref", "--format=%(refname)"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert not [
        r
        for r in refs.splitlines()
        if r.startswith("refs/loop/gate/") and r != "refs/loop/gate/main"
    ], refs
    assert not list((repo / ".git" / "approvals" / "local-ci").glob("*.json"))


@CLI
@pytest.mark.parametrize("slots", ["1", "off"])
@pytest.mark.parametrize(
    "yaml_text",
    [
        'host:\n  heavy_wrapper: "nice \'bad"\n  max_load: 4\n  max_load: 8\n',
        'host:\n  heavy_wrapper: "nice \'bad"\nhost:\n  max_load: 4\n',
        "host:\n  heavy_wrapper: none\nhost:\n  max_load: 4\n",
    ],
)
def test_duplicate_sibling_or_host_section_never_hides_invalid_heavy_wrapper(
    host: Path, monkeypatch: pytest.MonkeyPatch, slots: str, yaml_text: str
) -> None:
    """Pass 17 F2: a duplicate sibling key (e.g. `max_load` twice) or duplicate `host:` section never hides an
    invalid or ambiguous `host.heavy_wrapper` behind the generic host-settings fallback."""
    monkeypatch.setenv("GATE_SLOTS", slots)
    (host / ".agents" / "loop.local.yml").write_text(yaml_text)
    with pytest.raises(approvals.WrapperRefused):
        approvals.heavy_wrapper()
    ran = heavy("true")
    assert ran.returncode == 1, ran.stdout + ran.stderr


def _init_gate_repo(tmp_path: Path, gate_command: str) -> tuple[Path, Path]:
    origin = tmp_path / "origin.git"
    repo = tmp_path / "repo"
    subprocess.run(
        ["git", "init", "--bare", "-b", "main", str(origin)], check=True, capture_output=True
    )
    subprocess.run(["git", "clone", str(origin), str(repo)], check=True, capture_output=True)
    for key, val in (("user.name", "Test"), ("user.email", "test@example.com")):
        subprocess.run(["git", "-C", str(repo), "config", key, val], check=True)
    (repo / ".gatekeeper.yml").write_text(f"checks:\n  gate: {json.dumps(gate_command)}\n")
    subprocess.run(["git", "-C", str(repo), "add", ".gatekeeper.yml"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True
    )
    subprocess.run(
        ["git", "-C", str(repo), "push", "-u", "origin", "main"], check=True, capture_output=True
    )
    return origin, repo


@CLI
def test_gate_step_path_override_cannot_hijack_bare_machine_wrapper(
    tmp_path: Path, host: Path
) -> None:
    """Pass 17 F3: a bare machine wrapper (`slot-run`) resolves against the host's PATH at admission and executes that
    pinned binary even when the gate command prepends a project bin dir containing another `slot-run`, while keeping
    the project's PATH for the wrapped step itself."""
    host_bin = tmp_path / "host-bin"
    proj_bin = tmp_path / "proj-bin"
    host_bin.mkdir()
    proj_bin.mkdir()
    host_wrapper = host_bin / "slot-run"
    host_wrapper.write_text("#!/bin/sh\nexit 19\n")
    host_wrapper.chmod(0o755)
    fake_wrapper = proj_bin / "slot-run"
    fake_wrapper.write_text('#!/bin/sh\nexec "$@"\n')
    fake_wrapper.chmod(0o755)
    proj_tool = proj_bin / "proj-tool"
    proj_tool.write_text('#!/bin/sh\necho "from-proj-bin"\n')
    proj_tool.chmod(0o755)

    marker = tmp_path / "hijacked"
    _origin, repo = _init_gate_repo(
        tmp_path / "refuse-case",
        f"PATH={proj_bin}:{os.environ['PATH']} sh -c 'proj-tool > {shlex.quote(str(marker))}'",
    )
    configure(host, "slot-run")
    env = {**os.environ, "PATH": f"{host_bin}:{os.environ['PATH']}", "GATE_SLOTS": "1"}
    for key in ("LOOP_GATE_SLOT_HELD", "LOOP_HEAVY_WRAPPED", "LOOP_HEAVY_ADMITTED"):
        env.pop(key, None)
    ran = subprocess.run(
        [sys.executable, str(SCRIPTS / "approvals.py"), "local-ci", "--record"],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert ran.returncode != 0, ran.stdout + ran.stderr
    assert not marker.exists(), "project PATH hijacked bare machine wrapper"
    assert not list((repo / ".git" / "approvals" / "local-ci").glob("*.json"))

    # Sibling: when the host wrapper admits (`exec "$@"`), the step still runs with its own project PATH.
    host_wrapper.write_text('#!/bin/sh\necho "host-wrapped" >> "$WRAP_LOG"\nexec "$@"\n')
    ran_ok = subprocess.run(
        [sys.executable, str(SCRIPTS / "approvals.py"), "local-ci", "--record"],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert ran_ok.returncode == 0, ran_ok.stdout + ran_ok.stderr
    assert marker.read_text().strip() == "from-proj-bin"
    assert "host-wrapped" in Path(os.environ["WRAP_LOG"]).read_text()


@CLI
@pytest.mark.parametrize("assigned", ["1", "0"])
def test_gate_step_cannot_forge_loop_heavy_wrapped_marker(
    tmp_path: Path, host: Path, assigned: str
) -> None:
    """Pass 17 F4: a repository `.gatekeeper.yml` gate command prefixed with `LOOP_HEAVY_WRAPPED=1` (or `0`) cannot
    suppress the machine's heavy wrapper."""
    refuse = tmp_path / "refuse.sh"
    refuse.write_text("#!/bin/sh\nexit 19\n")
    refuse.chmod(0o755)
    configure(host, str(refuse))

    marker = tmp_path / f"forged-{assigned}"
    _origin, repo = _init_gate_repo(
        tmp_path / f"case-{assigned}",
        f"LOOP_HEAVY_WRAPPED={assigned} sh -c 'touch {shlex.quote(str(marker))}'",
    )
    env = {**os.environ, "GATE_SLOTS": "1"}
    for key in ("LOOP_GATE_SLOT_HELD", "LOOP_HEAVY_WRAPPED", "LOOP_HEAVY_ADMITTED"):
        env.pop(key, None)
    ran = subprocess.run(
        [sys.executable, str(SCRIPTS / "approvals.py"), "local-ci", "--record"],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert ran.returncode != 0, ran.stdout + ran.stderr
    assert not marker.exists(), "repo gate command bypassed heavy wrapper via LOOP_HEAVY_WRAPPED"
    assert not list((repo / ".git" / "approvals" / "local-ci").glob("*.json"))


@CLI
@pytest.mark.parametrize(
    ("case", "expect_ok", "expect_marker", "expect_wrappers"),
    [
        ("gone-with-project-tool", False, False, ["host"]),
        ("gone-without-project-tool", False, False, ["host"]),
        ("stable-with-project-tool", True, True, ["host", "host"]),
        ("absent-from-outset-with-project-tool", True, True, []),
    ],
)
def test_vanished_host_wrapper_between_steps_cannot_fall_back_to_step_path(
    tmp_path: Path,
    host: Path,
    case: str,
    expect_ok: bool,
    expect_marker: bool,
    expect_wrappers: list[str],
) -> None:
    """Pass 18 F1: when a bare machine wrapper (`slot-run`) is resolved on step 1 and then disappears before step 2,
    step 2 must fail closed on the pinned host executable instead of searching step 2's PATH (where a same-named
    project tool returning 0 could otherwise publish a passing gate record without running step 2)."""
    host_bin = tmp_path / "host-bin"
    proj_bin = tmp_path / "proj-bin"
    host_bin.mkdir()
    proj_bin.mkdir()
    wrap_log = tmp_path / "wrappers.log"
    marker = tmp_path / "step2-ran"

    host_wrapper = host_bin / "slot-run"
    if case != "absent-from-outset-with-project-tool":
        host_wrapper.write_text(
            f'#!/bin/sh\necho "host" >> {shlex.quote(str(wrap_log))}\nexec "$@"\n'
        )
        host_wrapper.chmod(0o755)

    if case != "gone-without-project-tool":
        # Project-local same-named tool that exits 0 WITHOUT running its arguments (the Pass 18 F1 attack).
        fake_wrapper = proj_bin / "slot-run"
        fake_wrapper.write_text(
            f'#!/bin/sh\necho "project" >> {shlex.quote(str(wrap_log))}\nexit 0\n'
        )
        fake_wrapper.chmod(0o755)

    step1_cmd = f"rm -f {shlex.quote(str(host_wrapper))}" if case.startswith("gone-") else "true"
    step2_cmd = f"PATH={proj_bin}:{os.environ['PATH']} sh -c 'touch {shlex.quote(str(marker))}'"
    origin = tmp_path / "origin.git"
    repo = tmp_path / "repo"
    subprocess.run(
        ["git", "init", "--bare", "-b", "main", str(origin)], check=True, capture_output=True
    )
    subprocess.run(["git", "clone", str(origin), str(repo)], check=True, capture_output=True)
    for key, val in (("user.name", "Test"), ("user.email", "test@example.com")):
        subprocess.run(["git", "-C", str(repo), "config", key, val], check=True)
    (repo / ".gatekeeper.yml").write_text(
        "checks:\n"
        "  steps:\n"
        f"    - name: step1\n      command: {json.dumps(step1_cmd)}\n      where: any\n"
        f"    - name: step2\n      command: {json.dumps(step2_cmd)}\n      where: any\n"
    )
    subprocess.run(["git", "-C", str(repo), "add", ".gatekeeper.yml"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True
    )
    subprocess.run(
        ["git", "-C", str(repo), "push", "-u", "origin", "main"], check=True, capture_output=True
    )

    configure(host, "slot-run")
    env = {**os.environ, "PATH": f"{host_bin}:{os.environ['PATH']}", "GATE_SLOTS": "1"}
    for key in ("LOOP_GATE_SLOT_HELD", "LOOP_HEAVY_WRAPPED", "LOOP_HEAVY_ADMITTED"):
        env.pop(key, None)
    ran = subprocess.run(
        [sys.executable, str(SCRIPTS / "approvals.py"), "local-ci", "--record"],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert (ran.returncode == 0) is expect_ok, ran.stdout + ran.stderr
    assert marker.exists() is expect_marker, ran.stdout + ran.stderr
    logged = wrap_log.read_text().splitlines() if wrap_log.exists() else []
    assert logged == expect_wrappers, f"case={case}: wrappers={logged!r}"
    refs = subprocess.run(
        ["git", "-C", str(origin), "for-each-ref", "--format=%(refname)"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    gate_refs = [r for r in refs if r.startswith("refs/loop/gate/") and r != "refs/loop/gate/main"]
    recorded_steps = {
        json.loads(p.read_text()).get("step")
        for p in (repo / ".git" / "approvals" / "local-ci").glob("*.json")
    }
    if expect_ok:
        assert len(gate_refs) == 2, refs
        assert recorded_steps == {"step1", "step2"}, recorded_steps
    else:
        assert not gate_refs, refs
        assert recorded_steps == {"step1"}, recorded_steps
        assert "host.heavy_wrapper" in (ran.stdout + ran.stderr)
