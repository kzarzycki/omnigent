# Burn-rate circuit breaker

A server-side monitor that watches how fast sessions burn tokens and money, and fences
and interrupts a runaway session before it empties a budget or a subscription quota.
Cumulative cost policies (``cost_budget`` and friends) only notice once a total is
crossed; this watches the *rate* over a sliding window, in tokens and quota as well as
USD, across a whole spawn tree and across all of one user's sessions.

It is **off by default** and needs two switches: the ``burn_rate_circuit_breaker``
release feature (``OMNIGENT_FEATURES=burn_rate_circuit_breaker``) and a ``mode`` in the
server config. Start in ``audit``, read the counters, then tune the thresholds.

```yaml
burn_rate_circuit_breaker:
  mode: audit                 # off | audit | enforce
  window: 10m                 # sliding window, at most 60m
  warn_ratio: 0.7             # warn at 70% of a trip level
  escalation_grace_seconds: 30
  settle_seconds: 5
  fence_ttl_seconds: 3600     # a fence lifts itself after this long
  weights: {cache_read: 0.1, cache_write: 1.25}
  session:                    # one root session and its sub-agents
    usd: 5
    weighted_tokens: 250000
    raw_tokens: 2000000
    retry_loop: {identical_calls: 8, consecutive_errors: 10, window: 2m}
  user:                       # all of one user's sessions together
    usd: 12
    weighted_tokens: 600000
    raw_tokens: 5000000
    quota_velocity_percent: 25
    quota_velocity_warn_percent: 15
  exclude:
    users: []
    projects: []
    labels: ["omni.role=verifier"]
```

The values above are the defaults; each is a starting point to calibrate.

## Signals

| Signal | Meaning |
|---|---|
| ``usd`` | Priced spend. A claude-native session counts the larger of its display and policy cost growth, so in-flight sub-agent spend counts once. |
| ``weighted_tokens`` | output + uncached input + ``cache_read`` × cache reads + ``cache_write`` × cache writes. |
| ``raw_tokens`` | input + output + cache read + cache write. |
| ``quota_velocity`` | Rise of a subscription window's ``used_percent`` over the window, never across a window reset (user scope only). |
| ``retry_loop`` | ``identical_calls`` identical tool calls, or ``consecutive_errors`` failing results in a row, within the retry window. |

## What a trip does

* **warn** (default 70% of the trip): an OTel counter, a log line and a
  ``session.circuit_breaker`` stream event. Nothing is cut.
* **trip** in ``enforce`` mode: a fence on the root session (a server-internal label, so it
  survives a restart) refuses new messages, session messages, scheduled prompts and the
  ``request`` and ``tool_call`` policy phases; the session and its active sub-agents are
  interrupted. A per-user trip cuts only the highest-burning active roots, until the rest
  are under the warn level; idle sessions are untouched.
* **escalation**: if the burn is still climbing after the settle window, the watchdog hard-stops
  the tree after ``escalation_grace_seconds``.
* **audit**: the same evaluation, logged and counted (``action=audit_trip``, ``mode=audit``),
  with no fence, interrupt or stop.

The monitor is in memory and single-replica: usage ingestion makes no database query or
write (an owner is looked up once per session); the database is touched only when a fence is
written or lifted. ``BurnRateBackend`` in ``omnigent/server/burn_rate_monitor.py`` is the seam
for a later APM or multi-replica backend.

## Metrics

* ``omnigent.burn_rate.tokens_per_minute`` (gauge; ``scope``, ``token_mode``, ``omnigent.harness``,
  ``omnigent.user``) and ``omnigent.burn_rate.cost_per_minute`` (gauge, USD/min).
* ``omnigent.circuit_breaker.events`` (counter; ``action`` = ``warn`` | ``interrupt`` |
  ``escalate_stop`` | ``audit_trip`` | ``resume``, ``signal``, ``scope``, ``mode``).

Resuming a fenced session, snoozing it and the owner's Inbox card arrive with a later change;
until then a fence ends when it expires.
