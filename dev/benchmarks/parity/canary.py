"""Scheduling, medians, SLO alerting and OTel emission for the parity canary.

Nothing here starts a CLI: a run takes a :class:`TrialRunner`, so tests drive it
with a fake and ``adapters.py`` supplies the live one. No type here carries prompt
or reply text, so none can reach a report or telemetry.
"""

from __future__ import annotations

import json
import math
import os
import statistics
import time
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Protocol

from opentelemetry import metrics, trace

METER_NAME = "omnigent.parity"

MIN_TRIALS = 5
MIN_VALID_SAMPLES = 3
BREACH_RUNS = 2

STANDALONE = "standalone"
NATIVE = "native"

OK = "ok"
FAILED = "failed"
AUTH_EXPIRED = "auth_expired"

# The Omnigent harness each standalone CLI is compared with.
HARNESSES = {"claude": "claude-native", "agy": "antigravity-native"}


@dataclass(frozen=True)
class Slo:
    """One non-LLM SLO: ``metric``/``variant`` and its ceiling per harness, in ms."""

    metric: str
    variant: str
    limit_ms: dict[str, float]


def _both(limit: float) -> dict[str, float]:
    return {"claude": limit, "agy": limit}


# The target SLOs of the latency parity epic (#3637).
SLOS: tuple[Slo, ...] = (
    Slo("spawn_delta_ms", "p50", {"claude": 500.0, "agy": 1500.0}),
    Slo("inject_delta_ms", "first", _both(250.0)),
    Slo("inject_delta_ms", "warm", _both(150.0)),
    Slo("tool_delta_ms", "p50", _both(15.0)),
    Slo("mcp_call_ms", "p50", _both(30.0)),
    Slo("mcp_call_ms", "p95", _both(80.0)),
)

METRIC_NAMES = tuple(dict.fromkeys(slo.metric for slo in SLOS))


@dataclass(frozen=True)
class TrialResult:
    """Timings of one trial of one arm. ``reason`` is a fixed code, never free text."""

    status: str = OK
    reason: str = ""
    spawn_ms: float | None = None
    inject_first_ms: float | None = None
    inject_warm_ms: float | None = None
    tool_ms: float | None = None
    turn_total_ms: float | None = None
    mcp_call_ms: tuple[float, ...] = ()


class TrialRunner(Protocol):
    """Runs one fresh session of one CLI, standalone or through Omnigent."""

    def run_trial(self, harness: str, arm: str) -> TrialResult:
        """Run one trial; report failures in the result rather than raising."""
        ...


def schedule(harnesses: Sequence[str], trials: int) -> list[tuple[str, int, str]]:
    """
    Return the ``(harness, pair, arm)`` order: paired and interleaved.

    The arm that goes first alternates by pair, so drift on the host (cache
    warmth, load) does not always land on the same arm.

    :raises ValueError: When *trials* is below :data:`MIN_TRIALS`.
    """
    if trials < MIN_TRIALS:
        raise ValueError(f"trials must be at least {MIN_TRIALS}")
    order: list[tuple[str, int, str]] = []
    for pair in range(trials):
        arms = (STANDALONE, NATIVE) if pair % 2 == 0 else (NATIVE, STANDALONE)
        order.extend((harness, pair, arm) for harness in harnesses for arm in arms)
    return order


@dataclass
class HarnessSummary:
    """Medians and failure counts of one harness in one run."""

    # "metric/variant" -> value in ms, or None when there were too few samples.
    values: dict[str, float | None] = field(default_factory=dict)
    samples: dict[str, int] = field(default_factory=dict)
    # "arm/status/reason" -> count.
    failures: dict[str, int] = field(default_factory=dict)
    turn_total_ms: dict[str, float] = field(default_factory=dict)


def _percentile(values: Sequence[float], fraction: float) -> float:
    ordered = sorted(values)
    return ordered[max(0, math.ceil(fraction * len(ordered)) - 1)]


def summarize(pairs: Sequence[dict[str, TrialResult]]) -> HarnessSummary:
    """
    Reduce one harness's pairs to medians.

    A delta is the median of the per-pair ``native - standalone`` differences; a
    pair with a failed arm, or missing that timing on either side, is left out.
    """
    summary = HarnessSummary()
    for pair in pairs:
        for arm, result in pair.items():
            if result.status != OK:
                key = f"{arm}/{result.status}/{result.reason}"
                summary.failures[key] = summary.failures.get(key, 0) + 1

    def put(key: str, samples: list[float], reduce: Callable[[list[float]], float]) -> None:
        summary.samples[key] = len(samples)
        summary.values[key] = reduce(samples) if len(samples) >= MIN_VALID_SAMPLES else None

    for key, attribute in (
        ("spawn_delta_ms/p50", "spawn_ms"),
        ("inject_delta_ms/first", "inject_first_ms"),
        ("inject_delta_ms/warm", "inject_warm_ms"),
        ("tool_delta_ms/p50", "tool_ms"),
    ):
        deltas = []
        for pair in pairs:
            base, ours = pair[STANDALONE], pair[NATIVE]
            before, after = getattr(base, attribute), getattr(ours, attribute)
            if base.status == OK == ours.status and before is not None and after is not None:
                deltas.append(after - before)
        put(key, deltas, statistics.median)

    calls = [ms for pair in pairs if pair[NATIVE].status == OK for ms in pair[NATIVE].mcp_call_ms]
    put("mcp_call_ms/p50", calls, statistics.median)
    put("mcp_call_ms/p95", calls, lambda values: _percentile(values, 0.95))

    for arm in (STANDALONE, NATIVE):
        totals = [
            total
            for pair in pairs
            if pair[arm].status == OK and (total := pair[arm].turn_total_ms) is not None
        ]
        if totals:
            summary.turn_total_ms[arm] = statistics.median(totals)
    return summary


def breaches_of(summaries: dict[str, HarnessSummary]) -> dict[str, bool]:
    """Return ``harness/metric/variant -> breached`` for every value that has data."""
    breaches = {}
    for harness, summary in summaries.items():
        for slo in SLOS:
            key = f"{slo.metric}/{slo.variant}"
            value = summary.values.get(key)
            if value is not None:
                breaches[f"{harness}/{key}"] = value > slo.limit_ms[harness]
    return breaches


ALERT_KINDS = ("slo_breach", "missing_data", "auth_expired")


@dataclass(frozen=True)
class Alert:
    """One alert: ``kind`` is ``slo_breach``, ``missing_data``, ``auth_expired`` or ``stale``."""

    kind: str
    target: str


def evaluate(summaries: dict[str, HarnessSummary], previous: dict[str, bool]) -> list[Alert]:
    """
    Alert on this run given the breach flags carried from earlier runs.

    An SLO breach alerts on the second consecutive run. Missing and
    auth-expired data alert at once.
    """
    alerts = []
    for target, breached in breaches_of(summaries).items():
        if breached and previous.get(target):
            alerts.append(Alert("slo_breach", target))
    for harness, summary in summaries.items():
        for key, value in summary.values.items():
            if value is None:
                alerts.append(Alert("missing_data", f"{harness}/{key}"))
        for key in summary.failures:
            arm, status, _reason = key.split("/", 2)
            if status == AUTH_EXPIRED:
                alerts.append(Alert("auth_expired", f"{harness}/{arm}"))
    return alerts


def load_state(path: Path) -> dict[str, Any]:
    """
    Read the carried run state; a missing file is an empty state.

    :raises ValueError: When the file exists but is not the state written by
        :func:`save_state`, so a damaged file never resets the breach history.
    """
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"breaches": {}, "timestamp": None}
    if not isinstance(state, dict) or not isinstance(state.get("breaches"), dict):
        raise ValueError(f"unreadable canary state: {path.name}")
    return state


def save_state(path: Path, breaches: dict[str, bool], timestamp: float) -> None:
    """Replace the state file atomically."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(
        json.dumps({"breaches": breaches, "timestamp": timestamp}), encoding="utf-8"
    )
    os.replace(temporary, path)


def check_stale(path: Path, max_age_s: float, now: float) -> list[Alert]:
    """Alert when no run has been recorded within *max_age_s*."""
    timestamp = load_state(path).get("timestamp")
    if timestamp is None or now - timestamp > max_age_s:
        return [Alert("stale", "canary")]
    return []


@dataclass
class RunReport:
    """The outcome of one canary run."""

    timestamp: float
    versions: dict[str, str]
    summaries: dict[str, HarnessSummary]
    alerts: list[Alert]

    @property
    def success(self) -> bool:
        """Whether every metric of every harness had trustworthy data."""
        return not any(a.kind in ("missing_data", "auth_expired") for a in self.alerts)


def emit(report: RunReport, meter: metrics.Meter) -> None:
    """Record the run's medians, failures, alerts and heartbeat."""
    gauges = {name: meter.create_gauge(f"{METER_NAME}.{name}", unit="ms") for name in METRIC_NAMES}
    samples = meter.create_gauge(f"{METER_NAME}.samples", unit="{sample}")
    failures = meter.create_counter(f"{METER_NAME}.failed_trials", unit="{trial}")
    # A gauge, not a counter: each run is its own process, so a counter never rises.
    alerts = meter.create_gauge(f"{METER_NAME}.alerts", unit="{alert}")
    for harness, summary in report.summaries.items():
        for key, value in summary.values.items():
            metric, variant = key.split("/")
            attributes = {"harness": harness, "variant": variant}
            samples.set(summary.samples[key], {**attributes, "metric": metric})
            if value is not None:
                gauges[metric].set(value, attributes)
        for key, count in summary.failures.items():
            arm, status, reason = key.split("/", 2)
            failures.add(
                count, {"harness": harness, "arm": arm, "status": status, "reason": reason}
            )
    for kind in ALERT_KINDS:
        alerts.set(sum(alert.kind == kind for alert in report.alerts), {"kind": kind})
    meter.create_gauge(f"{METER_NAME}.canary_success").set(int(report.success))
    meter.create_gauge(f"{METER_NAME}.canary_run_timestamp", unit="s").set(report.timestamp)


def run_canary(
    runner: TrialRunner,
    *,
    harnesses: Sequence[str],
    trials: int,
    state_path: Path,
    versions: dict[str, str],
    meter: metrics.Meter | None = None,
    tracer: trace.Tracer | None = None,
    clock: Callable[[], float] = time.time,
) -> RunReport:
    """Run every trial, summarize, alert against the stored state and emit."""
    order = schedule(harnesses, trials)
    state = load_state(state_path)
    tracer = tracer or trace.get_tracer(METER_NAME)
    pairs: dict[str, list[dict[str, TrialResult]]] = {
        harness: [{} for _ in range(trials)] for harness in harnesses
    }
    with tracer.start_as_current_span(f"{METER_NAME}.run"):
        for harness, pair, arm in order:
            with tracer.start_as_current_span(
                f"{METER_NAME}.trial",
                attributes={"harness": harness, "arm": arm, "pair": pair},
                record_exception=False,
                set_status_on_exception=False,
            ) as span:
                try:
                    result = runner.run_trial(harness, arm)
                except Exception as error:  # noqa: BLE001 - a crash is a failed trial
                    # The message can quote the pane, which holds prompt text.
                    result = TrialResult(status=FAILED, reason=type(error).__name__)
                span.set_attribute("status", result.status)
                for name, value in asdict(result).items():
                    if name.endswith("_ms") and isinstance(value, float):
                        span.set_attribute(name, value)
            pairs[harness][pair][arm] = result

    summaries = {harness: summarize(pairs[harness]) for harness in harnesses}
    report = RunReport(
        timestamp=clock(),
        versions=versions,
        summaries=summaries,
        alerts=evaluate(summaries, state["breaches"]),
    )
    # A target without data this run keeps its flag: a gap must not reset a breach.
    save_state(state_path, {**state["breaches"], **breaches_of(summaries)}, report.timestamp)
    emit(report, meter or metrics.get_meter(METER_NAME))
    return report
