# APM usage telemetry: schema, queries, dashboard

How to answer "what is using tokens and money, on which harness, and why?" from the
APM backend alone. No Omnigent CLI or endpoint is involved: the OTLP export from
`omnigent/runtime/telemetry.py` is the interface. Enable it with
`OMNIGENT_TELEMETRY_ENABLED=true` and the usual `OTEL_EXPORTER_OTLP_*` variables.

Two signals carry usage:

- **Metrics** (low cardinality, cheap, for trends and comparisons): defined in
  `omnigent/runtime/usage_metrics.py`. Query with PromQL.
- **Spans** (one per usage update, carries the session id and the "why" fields):
  defined in `omnigent/runtime/usage_spans.py`. Query with ClickHouse SQL.

Metrics tell you *who* spends; spans tell you *which session* and *why*.

## Metrics

Names below are the OTel names; Prometheus' OTLP translation turns `.` into `_`,
appends `_total` to counters and the unit (`USD`) to cost. Check your backend's
spelling once with `{__name__=~"omnigent_usage.*"}`.

| OTel metric | Prometheus name | Meaning |
|---|---|---|
| `omnigent.usage.tokens` | `omnigent_usage_tokens_total` | Tokens, split by `token.type` |
| `omnigent.usage.cost` | `omnigent_usage_cost_USD_total` | Priced spend in USD |

Labels (OTel key → Prometheus label):

| OTel key | Prometheus label | Values |
|---|---|---|
| `omnigent.harness` | `omnigent_harness` | e.g. `claude-native`, `codex-native`, `antigravity-native` |
| `omnigent.role` | `omnigent_role` | the session's `omni.role` label (`lead`, `worker`, `verifier`, `pm`, `cos`, ...); without one, `cron` for a scheduled run, `subagent` for a child session, else `interactive` |
| `omnigent.repo` | `omnigent_repo` | `owner/name` from `omni.repo`, else the `omni.pr` prefix, else the sandbox workspace, else the checkout's git `origin` (cached per path), else the session's project: its default workspace's repo, else its normalized name (no `/`); empty only without a project |
| `omnigent.pr` | `omnigent_pr` | the `omni.pr` label; empty when none |
| `model` | `model` | model id |
| `token.type` | `token_type` | `input`, `cache_read`, `cache_creation`, `output`, `reasoning` (tokens only) |

Also present: `omnigent.host.name`, `omnigent.agent.name`, `omnigent.project.name`,
`omnigent.user`.

Token semantics are the same for every harness:

- `input` is **uncached** input; cache reads and creations are separate types.
- `reasoning` is a **subset of `output`**. Never sum all token types for an output
  figure, and never add `reasoning` to `output`.
- Harnesses that report no reasoning emit no `reasoning` series.

## Spans

One span named `omnigent.usage.update` per usage write that grew. Summing its token
attributes equals the counters. Claude-native tokens sit on the existing
`claude_native.usage` span instead (the update span still carries the "why" fields).

| Attribute | Type | Meaning |
|---|---|---|
| `session.id` | string | Session the growth belongs to |
| `omnigent.harness`, `omnigent.role`, `omnigent.repo`, `omnigent.pr` | string | Same as the metric labels |
| `gen_ai.request.model` | string | Model |
| `gen_ai.usage.input_tokens` / `gen_ai.usage.output_tokens` | int | Uncached input and output of this update |
| `gen_ai.usage.cache_read_input_tokens` / `gen_ai.usage.cache_creation_input_tokens` | int | Cache split |
| `omnigent.usage.reasoning_tokens` | int | Reasoning, a subset of output |
| `omnigent.usage.cost_usd` | double | Priced USD of this update |
| `omnigent.active_pr` | string | The one PR the session works on (`omni.active_pr`, else a lone `omni.pr`, else the parent's, else the last of a list): not cut like the `omni.pr` list |
| `omnigent.activity`, `omnigent.subactivity` | string | What the update's cost went to; an update with no tool call is `reasoning` / `synthesis` |
| `omnigent.turn.llm_ms` | int | Wall-clock ms since the previous update spent on the model |
| `omnigent.turn.external_wait_ms` | int | Of that, ms spent in tools that finished (capped at the window) |
| `omnigent.turn.idle_ms` | int | Of that, ms the session waited for its user (a gap over 300 s with no tool seen or running) |
| `omnigent.usage.tool_output_bytes` | int | Tool-result bytes pulled in since the previous update |
| `omnigent.usage.context_tokens` | int | Context size at this update |
| `omnigent.usage.compaction` | bool | Context shrank under half of the previous update's |
| `omnigent.usage.compaction_tokens_saved` | int | Tokens the compaction dropped |

One `omnigent.activity.tool_call` span per tool call carries `omnigent.repo`,
`omnigent.project`, the tool's name and activity, and `omnigent.tool.output_bytes`
(int): the UTF-8 bytes of the stored result (a native result is capped at 1 MiB), `0`
for a call with no result. A lazy MCP wrapper call (`call_mcp_tool`) also carries
`omnigent.tool.mcp_server`, `omnigent.tool.mcp_tool` and `omnigent.tool.input_preview`
(`<server>/<tool>`), so group MCP latency by those.

In ClickHouse's OTel exporter schema (`otel_traces`) span attributes live in the
`SpanAttributes` map as strings, so the queries cast with `toInt64OrZero` /
`toFloat64OrZero`. Adjust the table name if your exporter uses another.

## PromQL

Tokens by harness, role, repo and model (last 24h):

```promql
sum by (omnigent_harness, omnigent_role, omnigent_repo, model) (
  increase(omnigent_usage_tokens_total{token_type=~"input|output|cache_creation"}[24h]))
```

USD by harness and role (last 24h):

```promql
sum by (omnigent_harness, omnigent_role) (increase(omnigent_usage_cost_USD_total[24h]))
```

Cache-miss ratio per harness (uncached input over all input):

```promql
sum by (omnigent_harness) (increase(omnigent_usage_tokens_total{token_type="input"}[24h]))
/ sum by (omnigent_harness) (increase(omnigent_usage_tokens_total{token_type=~"input|cache_read|cache_creation"}[24h]))
```

Reasoning share of output per harness:

```promql
sum by (omnigent_harness) (increase(omnigent_usage_tokens_total{token_type="reasoning"}[24h]))
/ sum by (omnigent_harness) (increase(omnigent_usage_tokens_total{token_type="output"}[24h]))
```

USD per million output tokens, per harness (a price-and-verbosity comparison):

```promql
1e6 * sum by (omnigent_harness) (increase(omnigent_usage_cost_USD_total[24h]))
/ sum by (omnigent_harness) (increase(omnigent_usage_tokens_total{token_type="output"}[24h]))
```

## ClickHouse SQL

Top sessions by cost (last 24h):

```sql
SELECT SpanAttributes['session.id'] AS session,
       SpanAttributes['omnigent.harness'] AS harness,
       SpanAttributes['omnigent.role'] AS role,
       SpanAttributes['omnigent.repo'] AS repo,
       sum(toFloat64OrZero(SpanAttributes['omnigent.usage.cost_usd'])) AS usd
FROM otel_traces
WHERE SpanName = 'omnigent.usage.update' AND Timestamp > now() - INTERVAL 1 DAY
GROUP BY session, harness, role, repo
ORDER BY usd DESC LIMIT 20
```

Why a harness is expensive: per-harness shape of an update.

```sql
SELECT SpanAttributes['omnigent.harness'] AS harness,
       count() AS updates,
       sum(toFloat64OrZero(SpanAttributes['omnigent.usage.cost_usd'])) AS usd,
       sum(toInt64OrZero(SpanAttributes['gen_ai.usage.output_tokens'])) AS output_tokens,
       sum(toInt64OrZero(SpanAttributes['omnigent.usage.reasoning_tokens'])) AS reasoning_tokens,
       sum(toInt64OrZero(SpanAttributes['omnigent.usage.tool_output_bytes'])) AS tool_output_bytes,
       avg(toInt64OrZero(SpanAttributes['omnigent.usage.context_tokens'])) AS avg_context_tokens,
       countIf(SpanAttributes['omnigent.usage.compaction'] = 'true') AS compactions,
       sum(toInt64OrZero(SpanAttributes['omnigent.usage.compaction_tokens_saved'])) AS compaction_tokens_saved
FROM otel_traces
WHERE SpanName = 'omnigent.usage.update' AND Timestamp > now() - INTERVAL 1 DAY
GROUP BY harness ORDER BY usd DESC
```

Spend by role within one harness (is it verifiers?); change the harness filter:

```sql
SELECT SpanAttributes['omnigent.role'] AS role,
       uniqExact(SpanAttributes['session.id']) AS sessions,
       sum(toFloat64OrZero(SpanAttributes['omnigent.usage.cost_usd'])) AS usd
FROM otel_traces
WHERE SpanName = 'omnigent.usage.update'
  AND SpanAttributes['omnigent.harness'] = 'codex-native'
  AND Timestamp > now() - INTERVAL 7 DAY
GROUP BY role ORDER BY usd DESC
```

## Walk-through: "what drives Codex tokens and cost, is it verifiers, why more than Claude or agy?"

1. **Is Codex bigger?** Run the USD-by-harness and tokens-by-harness queries.
2. **Is it verifiers?** Group by `omnigent_role` for `omnigent_harness="codex-native"`
   (PromQL) or run the role query above. A `verifier` row dominating answers it;
   `other` means the sessions carry no `omni.role` label.
3. **Which sessions?** Run top-sessions-by-cost, then filter `session.id` to read one
   session's updates in time order.
4. **Why more than Claude or agy?** Compare, per harness: cache-miss ratio (a high ratio
   means context is re-sent uncached), reasoning share of output, USD per million output
   tokens (price and model mix), and from the span query the average context size,
   tool-output bytes per update and compactions.

Recording numbers from a live backend into this section is still to do: it needs an
APM instance holding real sessions, which was not available when this was written.

## Dashboard

`deploy/grafana/omnigent-usage.json` is a Grafana dashboard (Prometheus datasource
`${DS_PROMETHEUS}`) with the metric queries above. Import it from Grafana, pick the
datasource. `tests/runtime/test_usage_apm_docs.py` fails when this page or the
dashboard drift from `usage_metrics.py` and `usage_spans.py`.
