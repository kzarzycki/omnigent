# Native parity canary

Layer 2 of the latency parity regression tests (#3637, #3706). It runs each real
CLI standalone and through Omnigent, paired and interleaved, and reports the
non-LLM differences. Layer 1 is the structural CI guard; this one needs real
logins, so it runs on a dedicated host and never in CI.

| Metric | Variant | What it is | SLO (claude / agy) |
| --- | --- | --- | --- |
| `omnigent.parity.spawn_delta_ms` | `p50` | launch or session create until the composer takes input | 500 / 1500 ms |
| `omnigent.parity.inject_delta_ms` | `first`, `warm` | submit until the CLI records the user turn | 250, 150 ms |
| `omnigent.parity.tool_delta_ms` | `p50` | tool call until its result, hooks included | 15 ms |
| `omnigent.parity.mcp_call_ms` | `p50`, `p95` | server `tools/call` less a `/health` round trip (absolute) | 30, 80 ms |

A delta is the median of `native - standalone` over the pairs where both arms
succeeded. Turn totals are reported for information and have no SLO. Telemetry and
the report carry numbers and fixed reason codes only, never prompt or reply text.

## Set up the host

1. Install the pinned `claude` and `agy`, log both in, and open each once in the
   workspace directory to accept its trust prompt.
2. Connect the host to the Omnigent server and note its host id.
3. To export telemetry set `OMNIGENT_TELEMETRY_ENABLED=1`,
   `OTEL_EXPORTER_OTLP_ENDPOINT` and, if the server needs a token,
   `OMNIGENT_PARITY_TOKEN`.

## Run

```bash
uv run --no-sync python -m dev.benchmarks.parity.run \
    --host-id "$HOST_ID" --workspace "$WORKSPACE" \
    --claude-model "$CLAUDE_MODEL" --claude-version "$CLAUDE_VERSION" \
    --agy-model "$AGY_MODEL" --agy-version "$AGY_VERSION"
```

The version arguments are the first line of each CLI's `--version`; a different
installed version fails that CLI's trials, so an upgrade cannot move the numbers
unnoticed. `--trials` is at least 5. Each run makes real model calls.

## Alerts

The exit code is 2 when the run alerts:

* `slo_breach`: a value is over its SLO in this run and in the last run that had
  data for it.
* `missing_data`: a value had fewer than 3 samples. Alerts at once.
* `auth_expired`: a CLI or the server rejected the login. Alerts at once.

The breach history lives in `--state` (default
`~/.omnigent/parity-canary-state.json`).

## Schedule

A canary that stops running reports nothing, so schedule the stale check apart
from the run. With cron, `canary.sh` being the run command above:

```cron
17 3 * * *  ./canary.sh || ./notify.sh "parity canary alerted"
17 9 * * *  uv run --no-sync python -m dev.benchmarks.parity.run --check-stale-hours 26 || ./notify.sh "parity canary stale"
```

With a metrics backend, alert on the same conditions. Prometheus names after
OTLP ingestion:

```yaml
groups:
  - name: omnigent-parity
    rules:
      # Which target alerted is in the run's JSON report.
      - alert: OmnigentParityCanaryNoData
        expr: absent_over_time(omnigent_parity_canary_run_timestamp_seconds[26h])
      - alert: OmnigentParityCanaryFailed
        expr: last_over_time(omnigent_parity_canary_success[26h]) == 0
      - alert: OmnigentParityCanaryAlerted
        expr: last_over_time(omnigent_parity_alerts[26h]) > 0
```
