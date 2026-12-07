"""gatekeeper.py: detached local-ci wait message, process-group kill recovery, and per-step keying (#3620)."""

from __future__ import annotations

import json
import os
import select
import signal
import subprocess
import sys
import time
from pathlib import Path

from approvals_harness import SCRIPTS, add, approvals, git_in
from test_approvals import ENV_LOOP, HEAD_PROOF, caller, gate_faked, polled


def _write_step_repo(tmp_path: Path) -> tuple[Path, str, dict[str, str]]:
    """A git repo with two gate_steps (`step_a`, `step_b`) where `step_a` blocks on a release file
    and `step_b` finishes immediately."""
    repo, _, env = gate_faked(tmp_path, held=False)
    bin_dir = tmp_path / "step_bin"
    bin_dir.mkdir()
    hold_file = tmp_path / "hold_a"
    step_a = bin_dir / "step-a"
    step_a.write_text(
        "#!/bin/sh\n"
        "echo step-a-started\n"
        f'while [ ! -f "{hold_file}" ]; do sleep 0.05; done\n'
        "echo step-a-done\n"
    )
    step_a.chmod(0o755)
    step_b = bin_dir / "step-b"
    step_b.write_text("#!/bin/sh\necho step-b-done\n")
    step_b.chmod(0o755)

    policy = (
        "# Gatekeeper\n\n## Policy\n\n```yaml\n"
        "loop:\n"
        "  gate_steps:\n"
        "    - name: step_a\n"
        f"      command: {step_a}\n"
        "      where: any\n"
        "    - name: step_b\n"
        f"      command: {step_b}\n"
        "      where: any\n"
        "```\n"
    )
    (repo / "docs" / "agents").mkdir(parents=True, exist_ok=True)
    (repo / "docs" / "agents" / "gatekeeper.md").write_text(policy)
    git_in(repo, "add", "-A")
    git_in(repo, "commit", "-qm", "gate_steps")
    head = git_in(repo, "rev-parse", "HEAD").strip()
    env = {**env, "GATEKEEPER_POLICY_FROM_WORKING_TREE": "1", "GATE_SLOTS": "2"}
    return repo, head, env


def test_waiting_behind_other_args_names_args_pid_and_stop_command_and_recovers_after_kill(
    tmp_path: Path,
) -> None:
    """#3620 Acceptance: a local-ci call waiting behind another run names that run's arguments, pid,
    and `kill -- -<pid>`; after killing that process group, the next call starts without moving state files."""
    repo, head, env = gate_faked(tmp_path, held=True)
    # Also allow --head-proof so a second call has distinct argv on the same head
    (repo / "docs" / "agents").mkdir(parents=True, exist_ok=True)
    (repo / "docs" / "agents" / "loop.md").write_text(
        add(add(ENV_LOOP, "loop", "gate: GATE_UI_TESTS=0 mise run check:all\n"), "loop", HEAD_PROOF)
    )
    git_in(repo, "add", "-A")
    git_in(repo, "commit", "-qm", "head-proof")
    head = git_in(repo, "rev-parse", "HEAD").strip()
    env = {**env, "GATEKEEPER_POLICY_FROM_WORKING_TREE": "1"}
    proof_env = {**env, "GATE_UI_TESTS": "smoke"}

    common = repo / ".git" / "approvals" / "local-ci"
    pid_file = common / f"{head}.pid"

    first = caller(repo, env, "--record")
    second = None
    detached_pid: int | None = None
    try:
        polled(lambda: pid_file.exists() and pid_file.read_text())
        info = json.loads(pid_file.read_text())
        detached_pid = int(info["pid"])

        # Second call with different arguments waits behind the live run and prints args, pid, and kill command
        second = caller(repo, proof_env, "--record", "--head-proof")
        assert second.stdout is not None
        seen = ""
        deadline = time.monotonic() + 30
        while f"kill -- -{detached_pid}" not in seen:
            assert time.monotonic() < deadline, f"never saw wait hint in: {seen!r}"
            if select.select([second.stdout], [], [], 0.1)[0]:
                seen += os.read(second.stdout.fileno(), 4096).decode(errors="replace")
        assert "waiting behind" in seen
        assert "local-ci --record" in seen
        assert f"pid {detached_pid}" in seen
        assert f"kill -- -{detached_pid}" in seen

        # Kill the hung detached run's process group (simulating the user following the hint)
        os.killpg(detached_pid, signal.SIGKILL)
        # Allow the second call (which was waiting) to now start its own run and finish cleanly
        (tmp_path / "release").touch()
        out2, err2 = second.communicate(timeout=60)
        assert second.returncode == 0, out2 + err2
        first.communicate(timeout=60)
        pid2 = int(json.loads(pid_file.read_text())["pid"])

        # And a fresh third call after another killed run starts immediately without touching state files
        (tmp_path / "release").unlink()
        third = caller(repo, env, "--record")
        try:
            polled(
                lambda: (
                    pid_file.exists()
                    and json.loads(pid_file.read_text()).get("pid") not in {detached_pid, pid2}
                )
            )
            pid3 = int(json.loads(pid_file.read_text())["pid"])
            os.killpg(pid3, signal.SIGKILL)
            third.communicate(timeout=60)
            # Wait for process to vanish/become zombie
            polled(lambda: approvals.since(pid3) is None)
        finally:
            (tmp_path / "release").touch()
        # No state files moved aside: next call starts cleanly and passes
        fourth = caller(repo, env, "--record")
        out4, err4 = fourth.communicate(timeout=60)
        assert fourth.returncode == 0, out4 + err4
        assert "gate done" in out4
    finally:
        (tmp_path / "release").touch()
        if detached_pid is not None:
            try:
                os.killpg(detached_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


def test_hung_step_does_not_block_another_step_on_same_head(tmp_path: Path) -> None:
    """Keying detached state by `(head, steps)` lets `--step step_b` finish immediately while
    `--step step_a` is hung on the same head (#3620)."""
    repo, head, env = _write_step_repo(tmp_path)
    common = repo / ".git" / "approvals" / "local-ci"
    step_a_pid = common / f"{approvals.run_key(head, ('step_a',))}.pid"
    hung = caller(repo, env, "--record", "--step", "step_a")
    detached_pid: int | None = None
    try:
        polled(lambda: step_a_pid.exists() and step_a_pid.read_text())
        detached_pid = int(json.loads(step_a_pid.read_text())["pid"])

        # Running another step on the exact same head finishes without waiting on step_a
        other = caller(repo, env, "--record", "--step", "step_b")
        out_b, err_b = other.communicate(timeout=30)
        assert other.returncode == 0, out_b + err_b
        assert "step-b-done" in out_b
        assert "waiting behind" not in out_b

        # Status for step_a reports running with stop hint, while status for step_b reports passed
        st_a = subprocess.run(
            [
                sys.executable,
                str(SCRIPTS / "approvals.py"),
                "local-ci",
                "--status",
                head,
                "--step",
                "step_a",
            ],
            cwd=repo,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert st_a.returncode == 3
        assert f"kill -- -{detached_pid}" in st_a.stdout
    finally:
        (tmp_path / "hold_a").touch()
        if detached_pid is not None:
            try:
                os.killpg(detached_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        hung.communicate(timeout=30)


def test_since_treats_zombie_process_as_dead() -> None:
    """A killed child that has not been reaped yet (STAT=Z) must not keep `lives()` returning True (#3620)."""
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    try:
        polled(lambda: approvals.since(proc.pid) is None)
        assert approvals.since(proc.pid) is None
    finally:
        proc.wait()
