"""The usage counters and rate-limit gauges reach a real OpenTelemetry reader."""

from __future__ import annotations

import pytest
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

from omnigent.runtime import usage_metrics

_UNSPLIT = {
    "model": "m",
    "omnigent.harness": "unknown",
    "omnigent.host.name": "unknown",
    "omnigent.agent.name": "unknown",
    "omnigent.project.name": "",
    "omnigent.role": "other",
    "omnigent.pr": "",
    "omnigent.user": "unknown",
    "omnigent.repo": "",
}


def _points(reader: InMemoryMetricReader) -> dict[str, list[tuple[dict, float]]]:
    data = reader.get_metrics_data()
    assert data is not None
    return {
        metric.name: [(dict(p.attributes or {}), p.value) for p in metric.data.data_points]
        for resource in data.resource_metrics
        for scope in resource.scope_metrics
        for metric in scope.metrics
    }


def test_usage_growth_and_rate_limits_export(monkeypatch: pytest.MonkeyPatch) -> None:
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    monkeypatch.setenv("OMNIGENT_TELEMETRY_ENABLED", "true")
    monkeypatch.setattr(usage_metrics.otel_metrics, "get_meter", provider.get_meter)
    usage_metrics._instruments.cache_clear()
    try:
        usage_metrics.record_usage_growth(
            {"input_tokens": 10, "output_tokens": 0, "total_tokens": 99, "total_cost_usd": 0.5},
            model="m",
        )
        usage_metrics.record_usage_growth({"input_tokens": 5, "total_cost_usd": -1.0}, model="m")
        usage_metrics.record_rate_limits(
            {
                "limit_id": "codex",
                "primary": {"used_percent": 80.0, "window_minutes": 10080, "resets_at": 17},
            }
        )
        points = _points(reader)
    finally:
        usage_metrics._instruments.cache_clear()

    # Zero, negative and ``total_tokens`` entries add nothing.
    assert points[usage_metrics.TOKENS_METRIC_NAME] == [({**_UNSPLIT, "token.type": "input"}, 15)]
    assert points[usage_metrics.COST_METRIC_NAME] == [(_UNSPLIT, pytest.approx(0.5))]
    window = {"limit_id": "codex", "window": "primary", "window_minutes": 10080}
    assert points[usage_metrics.RATE_LIMIT_USED_METRIC_NAME] == [(window, 80.0)]
    assert points[usage_metrics.RATE_LIMIT_RESETS_AT_METRIC_NAME] == [(window, 17)]


def test_usage_growth_carries_harness_host_agent_project_role_pr_and_user(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reader = InMemoryMetricReader()
    monkeypatch.setenv("OMNIGENT_TELEMETRY_ENABLED", "true")
    monkeypatch.setattr(
        usage_metrics.otel_metrics, "get_meter", MeterProvider(metric_readers=[reader]).get_meter
    )
    usage_metrics._instruments.cache_clear()
    try:
        usage_metrics.record_usage_growth(
            {"output_tokens": 3, "total_cost_usd": 0.25},
            model="m",
            harness="claude-native",
            host_name="laptop",
            agent_name="claude",
            project_name="infra",
            role="verifier",
            pr="123",
            user="alice",
            repo="o/r",
        )
        points = _points(reader)
    finally:
        usage_metrics._instruments.cache_clear()

    split = {
        "model": "m",
        "omnigent.harness": "claude-native",
        "omnigent.host.name": "laptop",
        "omnigent.agent.name": "claude",
        "omnigent.project.name": "infra",
        "omnigent.role": "verifier",
        "omnigent.pr": "123",
        "omnigent.user": "alice",
        "omnigent.repo": "o/r",
    }
    assert points[usage_metrics.TOKENS_METRIC_NAME] == [({**split, "token.type": "output"}, 3)]
    assert points[usage_metrics.COST_METRIC_NAME] == [(split, pytest.approx(0.25))]


def test_repo_from_pr_reads_only_a_prefix_that_names_the_repo() -> None:
    assert usage_metrics.repo_from_pr("o/r#42") == "o/r"
    assert usage_metrics.repo_from_pr("o/r#42,o/r#43") == "o/r"
    assert usage_metrics.repo_from_pr("42") == ""
    assert usage_metrics.repo_from_pr(None) == ""


def test_repo_from_git_origin_reads_the_checkout_and_caches(
    tmp_path: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    usage_metrics._origin_cache.clear()
    checkout = tmp_path / "checkout"  # type: ignore[operator]
    checkout.mkdir()
    subprocess.run(["git", "init", "-q", str(checkout)], check=True)
    subprocess.run(
        ["git", "-C", str(checkout), "remote", "add", "origin", "https://example.com/o/r.git"],
        check=True,
    )
    assert usage_metrics.repo_from_git_origin(str(checkout)) == "o/r"

    def boom(*_a: object, **_k: object) -> None:
        raise AssertionError("second lookup must come from the cache")

    monkeypatch.setattr(usage_metrics.subprocess, "run", boom)
    assert usage_metrics.repo_from_git_origin(str(checkout)) == "o/r"


def test_repo_from_git_origin_is_empty_when_there_is_nothing_to_read(
    tmp_path: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    usage_metrics._origin_cache.clear()
    assert usage_metrics.repo_from_git_origin(None) == ""
    assert usage_metrics.repo_from_git_origin("/no/such/dir") == ""
    plain = tmp_path / "plain"  # type: ignore[operator]
    plain.mkdir()
    assert usage_metrics.repo_from_git_origin(str(plain)) == ""

    def slow(*_a: object, **_k: object) -> None:
        raise subprocess.TimeoutExpired("git", 1.0)

    monkeypatch.setattr(usage_metrics.subprocess, "run", slow)
    usage_metrics._origin_cache.clear()
    assert usage_metrics.repo_from_git_origin(str(plain)) == ""
