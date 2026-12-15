"""Property-based invariants for gatekeeper duration parsing, policy validation, and verifier reports (#4228)."""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import sys
import tempfile
from datetime import timedelta
from pathlib import Path

import pytest
import yaml
from hypothesis import example, given, settings
from hypothesis import strategies as st

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "gatekeeper/skills/gatekeeper/scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import gatekeeper as gk
from tools import pbt_plugin

# ---------------------------------------------------------------------------
# Hypothesis profile registration contract
# ---------------------------------------------------------------------------


def _run_nested_pytest(
    targets: Path | list[Path], *extra_args: str
) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if k != "PYTEST_ADDOPTS"}
    paths = [str(targets)] if isinstance(targets, Path) else [str(p) for p in targets]
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-c",
            str(ROOT / "pyproject.toml"),
            "-p",
            "no:cacheprovider",
            *extra_args,
            *paths,
        ],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_hypothesis_profiles_are_registered_with_pr_default(tmp_path: Path) -> None:
    """tools/pbt_plugin.py registers pr (active default), verify, and nightly profiles."""
    assert callable(pbt_plugin.register_profiles)
    pr = settings.get_profile("pr")
    verify = settings.get_profile("verify")
    nightly = settings.get_profile("nightly")

    assert pr.derandomize is True
    assert 50 <= pr.max_examples <= 100
    assert verify.derandomize is False
    assert 200 <= verify.max_examples <= 300
    assert nightly.derandomize is False
    assert nightly.max_examples >= 500

    # Verify `pr` is actually the active default in a fresh pytest process with no profile flag.
    probe = tmp_path / "test_default_profile_probe.py"
    probe.write_text(
        "from hypothesis import settings\n"
        "def test_active_default() -> None:\n"
        "    cur = settings()\n"
        "    assert cur.derandomize is True\n"
        "    assert 50 <= cur.max_examples <= 100\n",
        encoding="utf-8",
    )
    run = _run_nested_pytest(probe, "-n", "0", "-s")
    assert run.returncode == 0, run.stdout + run.stderr


_REPLAY_RE = re.compile(
    r"PBT profile=verify seed=(\d+) — replay: ((?:SHARD_INDEX=\d+ SHARD_COUNT=\d+ )?pytest [^\n]+)"
)


def _run_printed_replay(cmd: str) -> subprocess.CompletedProcess[str]:
    """Execute the printed replay command unchanged (applying any leading VAR=VAL env assignments)."""
    tokens = shlex.split(cmd)
    env = {k: v for k, v in os.environ.items() if k != "PYTEST_ADDOPTS"}
    idx = 0
    while idx < len(tokens) and "=" in tokens[idx] and tokens[idx] != "pytest":
        key, val = tokens[idx].split("=", 1)
        env[key] = val
        idx += 1
    assert tokens[idx] == "pytest", tokens
    return subprocess.run(
        [sys.executable, "-m", *tokens[idx:]],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_strip_emitted_flags_drops_all_three_flag_forms() -> None:
    """_strip_emitted_flags drops space-separated, '='-prefixed, and attached '-n' flags while keeping other args."""
    args = (
        "-n",
        "2",
        "--numprocesses=4",
        "-n0",
        "-nauto",
        "--dist",
        "loadfile",
        "--dist=loadscope",
        "--hypothesis-profile",
        "verify",
        "--hypothesis-profile=nightly",
        "--hypothesis-seed",
        "123",
        "--hypothesis-seed=456",
        "--no-header",
        "-k",
        "foo",
        "tests/test_example.py",
    )
    assert pbt_plugin._strip_emitted_flags(args) == [
        "--no-header",
        "-k",
        "foo",
        "tests/test_example.py",
    ]


def test_verify_profile_sharded_replay_includes_shard_env_and_replays_identically(
    tmp_path: Path,
) -> None:
    """Sharded (-n 0 + SHARD_INDEX/SHARD_COUNT) verify run prefixes shard env on the replay line and replays identically."""
    probes, out_file = _write_seed_probes(tmp_path)
    env = {k: v for k, v in os.environ.items() if k != "PYTEST_ADDOPTS"}
    env["SHARD_INDEX"] = "0"
    env["SHARD_COUNT"] = "2"
    sharded = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-c",
            str(ROOT / "pyproject.toml"),
            "-p",
            "no:cacheprovider",
            "-n",
            "0",
            "--hypothesis-profile=verify",
            *[str(p) for p in probes],
        ],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert sharded.returncode == 0, sharded.stdout + sharded.stderr
    matches = _REPLAY_RE.findall(sharded.stdout)
    assert len(matches) >= 2, sharded.stdout
    _, cmd = matches[0]
    assert cmd.startswith("SHARD_INDEX=0 SHARD_COUNT=2 pytest -n 0 "), cmd
    vals_1 = out_file.read_text(encoding="utf-8").splitlines()
    assert len(vals_1) == 10  # shard 0 of 2 runs one of the two equal-sized probe files

    out_file.unlink(missing_ok=True)
    replay = _run_printed_replay(cmd)
    assert replay.returncode == 0, replay.stdout + replay.stderr
    assert out_file.read_text(encoding="utf-8").splitlines() == vals_1


def _write_seed_probes(tmp_path: Path) -> tuple[list[Path], Path]:
    probes = [tmp_path / "test_seed_replay_a.py", tmp_path / "test_seed_replay_b.py"]
    out_file = tmp_path / "drawn.log"
    for idx, probe in enumerate(probes):
        probe.write_text(
            "from pathlib import Path\n"
            "from hypothesis import given, settings, strategies as st\n"
            "@settings(max_examples=10)\n"
            "@given(x=st.integers(min_value=-100000, max_value=100000))\n"
            f"def test_emit_{idx}(x: int) -> None:\n"
            f"    with Path({str(out_file)!r}).open('a', encoding='utf-8') as f:\n"
            f"        f.write(f'{idx}:{{x}}\\n')\n",
            encoding="utf-8",
        )
    return probes, out_file


def test_verify_profile_serial_logs_seed_and_replays_identically(tmp_path: Path) -> None:
    """Serial (-n 0) verify run logs exact replay command (with -n 0 and paths) and replays identically unchanged."""
    probes, out_file = _write_seed_probes(tmp_path)
    serial = _run_nested_pytest(probes, "-n", "0", "--hypothesis-profile=verify")
    assert serial.returncode == 0, serial.stdout + serial.stderr
    matches = _REPLAY_RE.findall(serial.stdout)
    assert len(matches) >= 2, serial.stdout
    seed, cmd = matches[0]
    assert all(m == (seed, cmd) for m in matches), matches
    assert "-n 0" in cmd and str(probes[0]) in cmd and str(probes[1]) in cmd, cmd
    vals_1 = out_file.read_text(encoding="utf-8").splitlines()
    assert len(vals_1) == 20

    out_file.unlink(missing_ok=True)
    replay = _run_printed_replay(cmd)
    assert replay.returncode == 0, replay.stdout + replay.stderr
    assert out_file.read_text(encoding="utf-8").splitlines() == vals_1


def test_verify_profile_xdist_propagates_seed_and_replays_identically(tmp_path: Path) -> None:
    """Parallel (-n 2 --dist loadscope) verify run propagates seed via pytest_configure_node and replays unchanged."""
    probes, out_file = _write_seed_probes(tmp_path)
    par = _run_nested_pytest(
        probes, "-n", "2", "--dist", "loadscope", "--hypothesis-profile=verify"
    )
    assert par.returncode == 0, par.stdout + par.stderr
    matches = _REPLAY_RE.findall(par.stdout)
    assert len(matches) >= 2, par.stdout
    _, cmd = matches[0]
    assert "-n 2" in cmd and "--dist loadscope" in cmd and str(probes[0]) in cmd, cmd
    vals_1 = sorted(out_file.read_text(encoding="utf-8").splitlines())
    assert len(vals_1) == 20

    out_file.unlink(missing_ok=True)
    replay = _run_printed_replay(cmd)
    assert replay.returncode == 0, replay.stdout + replay.stderr
    assert sorted(out_file.read_text(encoding="utf-8").splitlines()) == vals_1


def test_nightly_workflow_wires_nightly_hypothesis_profile_only_on_scheduled_step() -> None:
    """engineering-ci.yml passes --hypothesis-profile=nightly only in the scheduled/full-dispatch step."""
    workflow = yaml.safe_load((ROOT / ".github/workflows/engineering-ci.yml").read_text("utf-8"))
    nightly_steps = []
    for job in workflow["jobs"].values():
        for step in job.get("steps", []):
            addopts = str(step.get("env", {}).get("PYTEST_ADDOPTS", ""))
            if "--hypothesis-profile=nightly" in addopts:
                nightly_steps.append(step)
    assert len(nightly_steps) == 1, nightly_steps
    cond = str(nightly_steps[0].get("if", ""))
    assert "schedule" in cond and "workflow_dispatch" in cond, cond


# ---------------------------------------------------------------------------
# Duration parsing invariants (gatekeeper.span)
# ---------------------------------------------------------------------------


@example(days=0, hours=0, minutes=0, seconds=1, pad="")
@example(days=7, hours=0, minutes=0, seconds=0, pad="  ")
@given(
    days=st.integers(min_value=0, max_value=365),
    hours=st.integers(min_value=0, max_value=23),
    minutes=st.integers(min_value=0, max_value=59),
    seconds=st.integers(min_value=0, max_value=59),
    pad=st.sampled_from(["", " ", "\t", "  "]),
)
def test_span_roundtrips_positive_durations(
    days: int, hours: int, minutes: int, seconds: int, pad: str
) -> None:
    parts = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    if minutes:
        parts.append(f"{minutes}m")
    if seconds:
        parts.append(f"{seconds}s")
    text = pad + "".join(parts) + pad
    expected = timedelta(days=days, hours=hours, minutes=minutes, seconds=seconds)
    if expected:
        assert gk.span(text) == expected
    else:
        assert gk.span(text) is None


@given(
    zeros=st.lists(st.sampled_from(["0d", "0h", "0m", "0s"]), min_size=0, max_size=4, unique=True),
)
def test_span_refuses_zero_durations(zeros: list[str]) -> None:
    order = {"d": 0, "h": 1, "m": 2, "s": 3}
    text = "".join(sorted(zeros, key=lambda part: order[part[-1]]))
    assert gk.span(text) is None


@given(
    bad=st.one_of(
        # Out-of-order units (e.g. seconds before minutes, hours before days)
        st.tuples(
            st.integers(min_value=1, max_value=99),
            st.integers(min_value=1, max_value=99),
            st.sampled_from([("s", "m"), ("m", "h"), ("h", "d"), ("s", "d"), ("m", "d")]),
        ).map(lambda t: f"{t[0]}{t[2][0]}{t[1]}{t[2][1]}"),
        # Negative numbers or unknown unit letters
        st.integers(min_value=1, max_value=99).map(lambda n: f"-{n}s"),
        st.tuples(
            st.integers(min_value=1, max_value=99),
            st.sampled_from(["w", "y", "ms", "x", "D", "H", "M", "S"]),
        ).map(lambda t: f"{t[0]}{t[1]}"),
        # Duplicate units
        st.tuples(
            st.integers(min_value=1, max_value=9),
            st.integers(min_value=1, max_value=9),
            st.sampled_from(["d", "h", "m", "s"]),
        ).map(lambda t: f"{t[0]}{t[2]}{t[1]}{t[2]}"),
    )
)
def test_span_refuses_malformed_or_out_of_order_durations(bad: str) -> None:
    assert gk.span(bad) is None


# ---------------------------------------------------------------------------
# Policy parsing & practice.test schema invariants
# ---------------------------------------------------------------------------

_SKILL_NAME = st.from_regex(r"[a-z][a-z0-9-]{0,20}", fullmatch=True)


@given(value=st.one_of(_SKILL_NAME, st.lists(_SKILL_NAME, min_size=1, max_size=4)))
def test_policy_accepts_valid_practice_test_values(value: str | list[str]) -> None:
    raw = yaml.safe_dump({"practice": {"test": value}}, sort_keys=False)
    parsed = gk.settings(raw)
    assert parsed["practice"]["test"] == value


@given(
    bad=st.one_of(
        st.none(),
        st.booleans(),
        st.integers(),
        st.dictionaries(st.text(min_size=1, max_size=5), st.text(max_size=5), max_size=2),
        st.sampled_from(["", "   ", "\t"]),
        st.just([]),
        st.lists(st.sampled_from(["", "  ", 42, True, None]), min_size=1, max_size=3),
    )
)
def test_policy_refuses_invalid_practice_test_values(bad: object) -> None:
    raw = yaml.safe_dump({"practice": {"test": bad}}, sort_keys=False)
    with pytest.raises(gk.Refused, match=r"practice\.test"):
        gk.settings(raw)


@given(
    unknown=st.from_regex(r"[a-z][a-z0-9_]{1,12}", fullmatch=True).filter(
        lambda k: k not in gk.STAGES
    )
)
def test_policy_drops_unknown_practice_keys_and_loop_config_refuses_them(unknown: str) -> None:
    raw = yaml.safe_dump({"practice": {unknown: "custom-skill"}}, sort_keys=False)
    parsed = gk.settings(raw)
    assert unknown not in parsed.get("practice", {})
    om_scripts = ROOT / "omnigent/skills/omnigent-agents/scripts"
    if str(om_scripts) not in sys.path:
        sys.path.insert(0, str(om_scripts))
    import loop_config

    with pytest.raises(loop_config.ConfigError, match=unknown):
        loop_config.validate_gatekeeper(yaml.safe_load(raw), ".gatekeeper.yml", strict=True)


@given(
    seconds=st.integers(min_value=1, max_value=3600),
    minutes=st.integers(min_value=1, max_value=120),
)
def test_policy_accepts_valid_timeout_durations(seconds: int, minutes: int) -> None:
    raw = yaml.safe_dump({"timeouts": {"test": f"{seconds}s", "run": f"{minutes}m"}})
    parsed = gk.settings(raw)
    assert parsed["timeouts"]["test"] == f"{seconds}s"
    assert parsed["timeouts"]["run"] == f"{minutes}m"


# ---------------------------------------------------------------------------
# Verifier report parsing & VERDICT / SATISFIED consistency invariants
# ---------------------------------------------------------------------------


def _build_report(
    blockers: int,
    majors: int,
    minors: int,
    *,
    claimed_satisfied: str,
    verdict_counts: tuple[int, int, int] | None = None,
) -> str:
    vb, vm, vn = verdict_counts if verdict_counts is not None else (blockers, majors, minors)
    lines = [
        "Verifier: cc/sonnet-5.5/high, pass 1",
        "",
        "## Criteria",
        "- C1: Before merge 1 — met",
        "",
        "## Correctness",
    ]
    idx = 1
    for sev, count in (("blocker", blockers), ("major", majors), ("minor", minors)):
        for _ in range(count):
            lines.append(f"### F{idx} ({sev}) src/app.py:{idx}: finding {idx}")
            lines.append("")
            if sev in ("blocker", "major"):
                lines.append("Breaks: Acceptance Before merge 1")
            lines.append("Caught by: test")
            lines.append("")
            idx += 1
    lines.extend(
        [
            "Head: " + "a" * 40,
            f"VERDICT: {vb} blocker, {vm} major, {vn} minor",
            f"SATISFIED: {claimed_satisfied}",
            "Risk: low — additive test",
        ]
    )
    return "\n".join(lines) + "\n"


@given(
    blockers=st.integers(min_value=0, max_value=3),
    majors=st.integers(min_value=0, max_value=3),
    minors=st.integers(min_value=0, max_value=4),
    claimed=st.sampled_from(["yes", "no"]),
)
def test_parse_report_enforces_satisfied_from_severity_counts(
    blockers: int, majors: int, minors: int, claimed: str
) -> None:
    text = _build_report(blockers, majors, minors, claimed_satisfied=claimed)
    with tempfile.TemporaryDirectory() as tmp:
        report = Path(tmp) / "report.md"
        report.write_text(text)
        _, head, found, closing, _ = gk.parse_report(report)
    assert head == "a" * 40
    assert len(found) == blockers + majors + minors
    expected_satisfied = "SATISFIED: no" if (blockers or majors) else "SATISFIED: yes"
    assert expected_satisfied in closing


@given(
    blockers=st.integers(min_value=0, max_value=2),
    majors=st.integers(min_value=0, max_value=2),
    minors=st.integers(min_value=0, max_value=2),
    delta=st.sampled_from([(1, 0, 0), (0, 1, 0), (0, 0, 1)]),
)
def test_parse_report_refuses_verdict_count_mismatch(
    blockers: int, majors: int, minors: int, delta: tuple[int, int, int]
) -> None:
    wrong = (blockers + delta[0], majors + delta[1], minors + delta[2])
    text = _build_report(blockers, majors, minors, claimed_satisfied="no", verdict_counts=wrong)
    with tempfile.TemporaryDirectory() as tmp:
        report = Path(tmp) / "report.md"
        report.write_text(text)
        with pytest.raises(gk.Refused, match=r"counts \d+ findings"):
            gk.parse_report(report)
