"""The parity canary: scheduling, medians, alerting, telemetry and record parsing."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from dev.benchmarks.parity import adapters, canary, run
from dev.benchmarks.parity.canary import (
    AUTH_EXPIRED,
    FAILED,
    NATIVE,
    STANDALONE,
    Alert,
    TrialResult,
)

_PANE_TEXT = "do-not-export-this-prompt"


def _result(arm: str, **changes: object) -> TrialResult:
    extra = 100.0 if arm == NATIVE else 0.0
    values: dict[str, object] = {
        "spawn_ms": 300.0 + extra,
        "inject_first_ms": 200.0 + extra,
        "inject_warm_ms": 150.0 + extra,
        "tool_ms": 40.0 + extra / 10,
        "turn_total_ms": 3000.0 + extra,
        "mcp_call_ms": (20.0, 21.0) if arm == NATIVE else (),
    }
    return TrialResult(**{**values, **changes})  # type: ignore[arg-type]


class _Runner:
    """Answers every trial with fixed timings, or *override*'s result."""

    def __init__(self, override=None) -> None:
        self.calls: list[tuple[str, str]] = []
        self._override = override

    def run_trial(self, harness: str, arm: str) -> TrialResult:
        self.calls.append((harness, arm))
        if self._override is not None:
            result = self._override(harness, arm)
            if result is not None:
                return result
        return _result(arm)


def _run(tmp_path: Path, runner: _Runner | None = None, **kwargs: object) -> canary.RunReport:
    return canary.run_canary(
        runner or _Runner(),
        harnesses=["claude", "agy"],
        trials=5,
        state_path=tmp_path / "state.json",
        versions={},
        **kwargs,  # type: ignore[arg-type]
    )


def test_schedule_is_paired_interleaved_and_alternates_first_arm() -> None:
    order = canary.schedule(["claude", "agy"], 5)

    assert order[:8] == [
        ("claude", 0, STANDALONE),
        ("claude", 0, NATIVE),
        ("agy", 0, STANDALONE),
        ("agy", 0, NATIVE),
        ("claude", 1, NATIVE),
        ("claude", 1, STANDALONE),
        ("agy", 1, NATIVE),
        ("agy", 1, STANDALONE),
    ]
    assert len(order) == 20
    with pytest.raises(ValueError, match="at least 5"):
        canary.schedule(["claude"], 4)


def test_delta_is_the_median_of_paired_differences_without_failed_trials() -> None:
    pairs = [
        {STANDALONE: TrialResult(spawn_ms=base), NATIVE: TrialResult(spawn_ms=ours)}
        for base, ours in ((100.0, 200.0), (500.0, 520.0), (300.0, 900.0))
    ]
    pairs.append(
        {
            STANDALONE: TrialResult(spawn_ms=1.0),
            NATIVE: TrialResult(status=FAILED, reason="not_ready", spawn_ms=99999.0),
        }
    )

    summary = canary.summarize(pairs)

    # Differences 100, 20, 600; a difference of medians would give 220.
    assert summary.values["spawn_delta_ms/p50"] == 100.0
    assert summary.samples["spawn_delta_ms/p50"] == 3
    assert summary.failures == {"native/failed/not_ready": 1}
    assert summary.values["tool_delta_ms/p50"] is None


def test_breach_alerts_only_on_the_second_consecutive_run(tmp_path: Path) -> None:
    def slow(harness: str, arm: str) -> TrialResult | None:
        return _result(arm, spawn_ms=5000.0) if (harness, arm) == ("claude", NATIVE) else None

    breach = Alert("slo_breach", "claude/spawn_delta_ms/p50")

    assert breach not in _run(tmp_path, _Runner(slow)).alerts
    assert breach in _run(tmp_path, _Runner(slow)).alerts
    assert breach not in _run(tmp_path).alerts
    assert breach not in _run(tmp_path, _Runner(slow)).alerts


def test_a_run_without_data_alerts_and_keeps_the_breach(tmp_path: Path) -> None:
    def slow(harness: str, arm: str) -> TrialResult | None:
        return _result(arm, spawn_ms=5000.0) if (harness, arm) == ("claude", NATIVE) else None

    def dead(harness: str, arm: str) -> TrialResult | None:
        return TrialResult(status=FAILED, reason="not_ready") if harness == "claude" else None

    _run(tmp_path, _Runner(slow))
    gap = _run(tmp_path, _Runner(dead))
    after = _run(tmp_path, _Runner(slow))

    assert Alert("missing_data", "claude/spawn_delta_ms/p50") in gap.alerts
    assert not gap.success
    assert Alert("slo_breach", "claude/spawn_delta_ms/p50") in after.alerts


def test_one_auth_expired_trial_alerts_at_once(tmp_path: Path) -> None:
    runner = _Runner()
    expired = TrialResult(status=AUTH_EXPIRED, reason="login_required")
    runner._override = lambda harness, arm: expired if len(runner.calls) == 1 else None

    report = _run(tmp_path, runner)

    assert report.alerts == [Alert("auth_expired", "claude/standalone")]
    assert not report.success


def test_otel_carries_medians_heartbeat_and_no_exception_text(tmp_path: Path) -> None:
    def boom(harness: str, arm: str) -> TrialResult | None:
        if harness == "agy":
            raise RuntimeError(_PANE_TEXT)
        return None

    reader = InMemoryMetricReader()
    exporter = InMemorySpanExporter()
    tracing = TracerProvider()
    tracing.add_span_processor(SimpleSpanProcessor(exporter))

    report = _run(
        tmp_path,
        _Runner(boom),
        meter=MeterProvider(metric_readers=[reader]).get_meter("test"),
        tracer=tracing.get_tracer("test"),
        clock=lambda: 1234.0,
    )

    data = reader.get_metrics_data()
    assert data is not None
    points = {
        metric.name: [
            (dict(p.attributes or {}), getattr(p, "value", None)) for p in metric.data.data_points
        ]
        for resource in data.resource_metrics
        for scope in resource.scope_metrics
        for metric in scope.metrics
    }
    for name in canary.METRIC_NAMES:
        assert {a["harness"] for a, _ in points[f"omnigent.parity.{name}"]} == {"claude"}
    assert points["omnigent.parity.spawn_delta_ms"][0][1] == 100.0
    assert points["omnigent.parity.canary_success"] == [({}, 0)]
    assert points["omnigent.parity.canary_run_timestamp"] == [({}, 1234.0)]
    assert ({"kind": "slo_breach"}, 0) in points["omnigent.parity.alerts"]
    spans = exporter.get_finished_spans()
    assert {s.name for s in spans} == {"omnigent.parity.run", "omnigent.parity.trial"}
    telemetry = data.to_json() + "".join(s.to_json() for s in spans) + str(report)
    assert "RuntimeError" in telemetry
    assert _PANE_TEXT not in telemetry


def test_damaged_state_is_an_error_not_an_empty_history(tmp_path: Path) -> None:
    state = tmp_path / "state.json"
    state.write_text("[]", encoding="utf-8")

    with pytest.raises(ValueError, match="unreadable"):
        _run(tmp_path)


def test_stale_check_alerts_without_a_recent_run(tmp_path: Path) -> None:
    state = tmp_path / "state.json"
    args = ["--state", str(state), "--check-stale-hours", "26"]

    assert run.main(args) == run.EXIT_ALERT
    canary.save_state(state, {}, 0.0)
    assert run.main(args) == run.EXIT_ALERT
    _run(tmp_path)
    assert run.main(args) == 0


@pytest.mark.parametrize(("installed", "code"), [("1.0", 0), ("2.0", run.EXIT_ALERT)])
def test_cli_fails_a_harness_whose_version_is_not_pinned(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    installed: str,
    code: int,
) -> None:
    monkeypatch.setattr(run, "cli_version", lambda command: installed)
    runner = _Runner()
    argv = ["--state", str(tmp_path / "s.json"), "--harness", "claude"]

    assert (
        run.main([*argv, "--claude-model", "m", "--claude-version", "1.0"], runner=runner) == code
    )

    assert len(runner.calls) == (10 if code == 0 else 0)
    assert json.loads(capsys.readouterr().out)["success"] is (code == 0)


def _claude_entry(second: float, kind: str, content: object, **message: object) -> dict:
    return {
        "type": kind,
        "timestamp": f"2026-01-01T00:00:{second:06.3f}Z",
        "message": {"content": content, **message},
    }


def test_claude_transcript_timings_come_from_the_latest_matching_turn() -> None:
    entries = [
        _claude_entry(0, "user", "go"),
        _claude_entry(1, "assistant", [], stop_reason="end_turn"),
        _claude_entry(10, "user", "go"),
        _claude_entry(11, "assistant", [{"type": "tool_use", "id": "t1"}]),
        _claude_entry(11.5, "user", [{"type": "tool_result", "tool_use_id": "t1"}]),
        _claude_entry(12, "assistant", [], stop_reason="end_turn"),
    ]

    turn = adapters.claude_turn(entries, "go")

    assert turn.tool_started_at and turn.tool_ended_at and turn.accepted_at and turn.ended_at
    assert turn.tool_ended_at - turn.tool_started_at == pytest.approx(0.5)
    assert turn.ended_at - turn.accepted_at == pytest.approx(2.0)


def test_agy_steps_give_the_same_timings() -> None:
    def step(kind: str, created: str, completed: str, **extra: object) -> dict:
        return {
            "type": f"CORTEX_STEP_TYPE_{kind}",
            "status": "CORTEX_STEP_STATUS_DONE",
            "metadata": {
                "createdAt": f"2026-01-01T00:00:{created}Z",
                "completedAt": f"2026-01-01T00:00:{completed}Z",
            },
            **extra,
        }

    steps = [
        step("USER_INPUT", "01.000000001", "01", userInput={"items": [{"text": "go"}]}),
        step("PLANNER_RESPONSE", "01", "02", plannerResponse={"toolCalls": [{}]}),
        step("RUN_COMMAND", "02.250000000", "02.750000000"),
        step("PLANNER_RESPONSE", "03", "04.5", plannerResponse={"response": "done"}),
    ]

    turn = adapters.agy_turn(steps, "go")

    assert turn.tool_started_at and turn.tool_ended_at and turn.accepted_at and turn.ended_at
    assert turn.tool_ended_at - turn.tool_started_at == pytest.approx(0.5)
    assert turn.ended_at - turn.accepted_at == pytest.approx(3.5)


def test_measure_turns_ignores_an_older_record_and_reports_first_and_warm() -> None:
    now = [0.0]

    def submit(prompt: str) -> None:
        now[0] = adapters.time.time()

    def record(prompt: str) -> adapters.Turn:
        at = now[0]
        return adapters.Turn(
            accepted_at=at + 0.1,
            tool_started_at=at + 0.2,
            tool_ended_at=at + 0.25,
            ended_at=at + 1.0,
        )

    timings = adapters.measure_turns(adapters._Session("", "", submit, record))

    assert timings.inject_first_ms == pytest.approx(100.0, abs=1)
    assert timings.inject_warm_ms == pytest.approx(100.0, abs=1)
    assert timings.tool_ms == pytest.approx(50.0, abs=1)
    assert timings.turn_total_ms == pytest.approx(2000.0, abs=2)


def test_login_notices_are_recognised() -> None:
    assert adapters.looks_auth_expired("API Error: 401 · Please run /login")
    assert not adapters.looks_auth_expired("? for shortcuts")
