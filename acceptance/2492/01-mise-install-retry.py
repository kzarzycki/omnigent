#!/usr/bin/env -S uv run -q --script
# /// script
# requires-python = ">=3.9"
# dependencies = ["pyyaml"]
# ///
"""setup-mise retries a failed mise install (checksum still verified) and both gate jobs use it."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
ACTION_PATH = ROOT / ".github/actions/setup-mise/action.yml"
GATE_PATH = ROOT / ".github/workflows/gate.yml"


def write_exec(path: Path, content: str) -> None:
    path.write_text(content)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def run_action_script(
    script: str,
    version: str,
    curl_script: str,
    sh_override: str | None = None,
) -> tuple[subprocess.CompletedProcess[str], str, list[str]]:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        fake_bin = tmp_path / "bin"
        fake_bin.mkdir()
        runner_temp = tmp_path / "runner_temp"
        runner_temp.mkdir()
        home_dir = tmp_path / "home"
        home_dir.mkdir()
        github_path = tmp_path / "github_path"
        github_path.write_text("")
        sleep_log = tmp_path / "sleeps.log"
        state_dir = tmp_path / "state"
        state_dir.mkdir()

        write_exec(fake_bin / "curl", curl_script)
        write_exec(
            fake_bin / "sleep",
            f"#!/bin/sh\necho \"$1\" >> '{sleep_log}'\n",
        )
        if sh_override is not None:
            write_exec(fake_bin / "sh", sh_override)

        env = os.environ.copy()
        env["PATH"] = f"{fake_bin}:{env['PATH']}"
        env["RUNNER_TEMP"] = str(runner_temp)
        env["GITHUB_PATH"] = str(github_path)
        env["HOME"] = str(home_dir)
        env["MISE_VERSION"] = version
        env["STATE_DIR"] = str(state_dir)

        proc = subprocess.run(
            [
                "/usr/bin/env",
                "bash",
                "--noprofile",
                "--norc",
                "-e",
                "-o",
                "pipefail",
                "-c",
                script,
            ],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        sleeps = sleep_log.read_text().splitlines() if sleep_log.exists() else []
        return proc, github_path.read_text(), sleeps


def main() -> int:
    action = yaml.safe_load(ACTION_PATH.read_text())
    gate = yaml.safe_load(GATE_PATH.read_text())

    # 1. Check action structure and default pin
    assert action["runs"]["using"] == "composite"
    default_version = "v2026.11.10"
    step = action["runs"]["steps"][0]
    assert step["shell"] == "bash"
    assert step["env"]["MISE_VERSION"] == default_version
    script = step["run"]

    # Check nothing disables checksum verification
    for forbidden in (
        "MISE_INSTALL_SKIP",
        "NO_CHECKSUM",
        "skip-checksum",
        "verify=false",
        "--insecure",
        "-k ",
    ):
        assert forbidden.lower() not in script.lower(), (
            f"unexpected verification bypass token: {forbidden}"
        )

    # 2. Check both gate.yml jobs
    for job_name in ("lint", "tests"):
        steps = gate["jobs"][job_name]["steps"]
        install_idx = next(i for i, s in enumerate(steps) if s.get("name") == "Install mise")
        assert steps[install_idx].get("uses") == "./.github/actions/setup-mise", (
            f"{job_name}: Install mise mismatch"
        )
        venv_step = steps[install_idx + 1]
        assert venv_step.get("name") == "Put the venv on PATH", f"{job_name}: missing venv step"
        assert 'echo "$GITHUB_WORKSPACE/.venv/bin" >> "$GITHUB_PATH"' in venv_step.get(
            "run", ""
        ), f"{job_name}: venv PATH line changed"
    print("PASS: YAML structure & gate.yml checks")

    # 3. Attempt 1 succeeds
    curl_ok = """#!/bin/sh
out=""
while [ $# -gt 0 ]; do
  if [ "$1" = "-o" ]; then out="$2"; shift 2; else shift; fi
done
cat <<'EOF' > "$out"
#!/bin/sh
if [ "$MISE_VERSION" != "v2026.11.10" ]; then exit 99; fi
mkdir -p "$HOME/.local/bin"
printf '#!/bin/sh\necho mise %s\n' "$MISE_VERSION" > "$HOME/.local/bin/mise"
chmod +x "$HOME/.local/bin/mise"
EOF
"""
    proc, gh_path, sleeps = run_action_script(script, default_version, curl_ok)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "mise installed on attempt 1/5" in proc.stdout
    assert sleeps == []
    assert gh_path.strip().endswith("/.local/bin")
    print("PASS: attempt 1 succeeds")

    # 4. Forced curl failure (HTTP 618) on attempt 1 leaves a partial file; attempt 2 succeeds
    curl_fail_once = """#!/bin/sh
count_file="$STATE_DIR/count"
n=$(cat "$count_file" 2>/dev/null || echo 0)
n=$((n + 1))
echo "$n" > "$count_file"
out=""
while [ $# -gt 0 ]; do
  if [ "$1" = "-o" ]; then out="$2"; shift 2; else shift; fi
done
if [ "$n" -eq 1 ]; then
  echo "echo SHOULD_NOT_RUN; exit 77" > "$out"
  echo "curl: (22) The requested URL returned error: 618" >&2
  exit 22
fi
cat <<'EOF' > "$out"
#!/bin/sh
mkdir -p "$HOME/.local/bin"
echo ok > "$HOME/.local/bin/mise"
EOF
"""
    proc, gh_path, sleeps = run_action_script(script, default_version, curl_fail_once)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "SHOULD_NOT_RUN" not in proc.stdout
    assert "::warning::mise install attempt 1/5 failed; retrying in 5s" in proc.stdout
    assert "mise installed on attempt 2/5" in proc.stdout
    assert sleeps == ["5"]
    assert gh_path.strip().endswith("/.local/bin")
    print("PASS: curl HTTP 618 on attempt 1 -> retries and succeeds on attempt 2")

    # 5. Checksum fetch fails (HTTP 618 on SHASUMS256.txt) on attempts 1 and 2; attempt 3 succeeds
    curl_installer_checksum_fails_twice = """#!/bin/sh
out=""
while [ $# -gt 0 ]; do
  if [ "$1" = "-o" ]; then out="$2"; shift 2; else shift; fi
done
cat <<'EOF' > "$out"
#!/bin/sh
count_file="$STATE_DIR/install_count"
n=$(cat "$count_file" 2>/dev/null || echo 0)
n=$((n + 1))
echo "$n" > "$count_file"
if [ "$n" -le 2 ]; then
  echo "curl: (22) The requested URL returned error: 618" >&2
  echo "no checksum for mise 2026.11.10 and linux-x64" >&2
  echo "mise: no checksum found for mise-v2026.11.10-linux-x64.tar.zst, refusing" >&2
  exit 1
fi
echo "mise: installed successfully"
EOF
"""
    proc, gh_path, sleeps = run_action_script(
        script, default_version, curl_installer_checksum_fails_twice
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "::warning::mise install attempt 1/5 failed; retrying in 5s" in proc.stdout
    assert "::warning::mise install attempt 2/5 failed; retrying in 10s" in proc.stdout
    assert "mise installed on attempt 3/5" in proc.stdout
    assert sleeps == ["5", "10"]
    assert gh_path.strip().endswith("/.local/bin")
    print("PASS: checksum 618 failure on attempts 1 & 2 -> retries and succeeds on attempt 3")

    # 6. All 5 attempts fail -> exits 1, sleeps 5/10/15/20, does not write GITHUB_PATH
    curl_always_fails = """#!/bin/sh
out=""
while [ $# -gt 0 ]; do
  if [ "$1" = "-o" ]; then out="$2"; shift 2; else shift; fi
done
cat <<'EOF' > "$out"
#!/bin/sh
echo "mise: no checksum found, refusing to install it unverified" >&2
exit 1
EOF
"""
    proc, gh_path, sleeps = run_action_script(script, default_version, curl_always_fails)
    assert proc.returncode == 1, f"expected exit 1, got {proc.returncode}"
    assert "::error::mise install failed after 5 attempts" in proc.stdout
    assert sleeps == ["5", "10", "15", "20"], f"unexpected sleeps: {sleeps}"
    assert gh_path == "", f"GITHUB_PATH should not be updated on failure, got {gh_path!r}"
    print("PASS: all 5 attempts fail -> exits 1 with backoff 5,10,15,20 and no GITHUB_PATH update")

    return 0


if __name__ == "__main__":
    sys.exit(main())
