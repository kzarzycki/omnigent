"""Run the parity canary once, or check that it is still running.

Exit codes: 0 no alerts, 2 alerts (SLO breach, missing or auth-expired data, stale
canary). Every other failure is a non-zero exit too.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from collections.abc import Sequence
from dataclasses import asdict
from pathlib import Path

from dev.benchmarks.parity import canary
from dev.benchmarks.parity.adapters import LiveRunner

EXIT_ALERT = 2
_DEFAULT_STATE = Path.home() / ".omnigent" / "parity-canary-state.json"


def cli_version(command: str) -> str:
    """Return the first line of ``<command> --version``, or ``""`` when it fails."""
    try:
        done = subprocess.run(
            [command, "--version"], capture_output=True, text=True, timeout=30, check=False
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    lines = done.stdout.strip().splitlines()
    return lines[0] if done.returncode == 0 and lines else ""


class _Pinned:
    """Fails every trial of a CLI whose installed version is not the pinned one."""

    def __init__(self, inner: canary.TrialRunner, mismatched: set[str]) -> None:
        self._inner = inner
        self._mismatched = mismatched

    def run_trial(self, harness: str, arm: str) -> canary.TrialResult:
        if harness in self._mismatched:
            return canary.TrialResult(status=canary.FAILED, reason="version_mismatch")
        return self._inner.run_trial(harness, arm)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, default=_DEFAULT_STATE)
    parser.add_argument(
        "--check-stale-hours",
        type=float,
        help="run no trials; alert when the last run is older than this",
    )
    parser.add_argument("--trials", type=int, default=canary.MIN_TRIALS)
    parser.add_argument(
        "--harness", action="append", choices=sorted(canary.HARNESSES), dest="harnesses"
    )
    parser.add_argument("--server", default="http://127.0.0.1:6767")
    parser.add_argument("--host-id", help="the server's id for this host")
    parser.add_argument("--workspace", type=Path, help="a directory both CLIs already trust")
    for harness in canary.HARNESSES:
        parser.add_argument(f"--{harness}-model", help=f"pinned {harness} model")
        parser.add_argument(f"--{harness}-version", help=f"pinned `{harness} --version` line")
    return parser


def _flush() -> None:
    from opentelemetry import metrics, trace

    for provider in (metrics.get_meter_provider(), trace.get_tracer_provider()):
        flush = getattr(provider, "force_flush", None)
        if flush is not None:
            flush()


def main(argv: Sequence[str] | None = None, *, runner: canary.TrialRunner | None = None) -> int:
    """Run the CLI; tests pass *runner* in place of the live adapters."""
    parser = _parser()
    args = parser.parse_args(argv)
    if args.check_stale_hours is not None:
        alerts = canary.check_stale(args.state, args.check_stale_hours * 3600, time.time())
        print(json.dumps({"alerts": [asdict(a) for a in alerts]}))
        return EXIT_ALERT if alerts else 0

    harnesses = args.harnesses or list(canary.HARNESSES)
    models, pins = {}, {}
    for harness in harnesses:
        models[harness] = getattr(args, f"{harness}_model")
        pins[harness] = getattr(args, f"{harness}_version")
        if not models[harness] or not pins[harness]:
            parser.error(f"--{harness}-model and --{harness}-version are required")
    if args.trials < canary.MIN_TRIALS:
        parser.error(f"--trials must be at least {canary.MIN_TRIALS}")
    if runner is None:
        if not args.host_id or not args.workspace:
            parser.error("--host-id and --workspace are required")
        token = os.environ.get("OMNIGENT_PARITY_TOKEN")
        runner = LiveRunner(
            workspace=args.workspace,
            server=args.server,
            host_id=args.host_id,
            models=models,
            headers={"Authorization": f"Bearer {token}"} if token else None,
        )

    from omnigent.runtime import telemetry

    telemetry.init("omni-parity-canary")
    versions = {harness: cli_version(harness) for harness in harnesses}
    report = canary.run_canary(
        _Pinned(runner, {h for h in harnesses if versions[h] != pins[h]}),
        harnesses=harnesses,
        trials=args.trials,
        state_path=args.state,
        versions=versions,
    )
    _flush()
    print(json.dumps({**asdict(report), "success": report.success}, indent=2))
    return EXIT_ALERT if report.alerts else 0


if __name__ == "__main__":
    sys.exit(main())
