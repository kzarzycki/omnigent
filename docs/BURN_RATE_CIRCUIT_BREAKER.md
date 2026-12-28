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
    weighted_tokens: 1500000
    raw_tokens: 15000000
    retry_loop: {identical_calls: 8, consecutive_errors: 10, window: 2m}
  user:                       # all of one user's sessions together
    usd: 25
    weighted_tokens: 5000000
    raw_tokens: 50000000
    quota_velocity_percent: 25
    quota_velocity_warn_percent: 15
  exclude:
    users: []
    projects: []
    labels: ["omni.role=verifier"]
  enforce_ceiling: true       # users may only tighten the limits above (default: multi-user only)
  warn_prompt: null           # optional text replacing the built-in warning guidance (max 1000 chars)
```

The values above are the defaults; each is a starting point to calibrate.

## Signals

| Signal | Meaning |
|---|---|
| ``usd`` | Priced spend. A claude-native session counts the larger of its display and policy cost growth, so in-flight sub-agent spend counts once. |
| ``weighted_tokens`` | output + uncached input + ``cache_read`` × cache reads + ``cache_write`` × cache writes. |
| ``raw_tokens`` | input + output + cache read + cache write. |
| ``quota_velocity`` | Rise of a subscription window's ``used_percent`` over the window, never across a window reset (user scope only). |
| ``retry_loop`` | ``identical_calls`` identical tool calls, or ``consecutive_errors`` failing results in a row, within the retry window. Successful ``mcp__code-mode__repl`` ``wait`` calls are not counted as identical calls. |

## What a trip does

* **warn** (default 70% of the trip): an OTel counter, a log line and a
  ``session.circuit_breaker`` stream event. Nothing is cut. In ``enforce`` mode the active
  sessions also get an in-band message: the ``[Burn-rate circuit breaker warning]`` header, the
  metric summary, a notice that the session will be fenced at the limit, and guidance on token
  efficiency (targeted file reads, no redundant tool calls, concise output, batched commands).
  An admin (``warn_prompt`` in the config, or Admin > Circuit Breaker) and each user (Settings >
  Circuit Breaker) may replace that last guidance sentence with their own text. The user's wins,
  then the admin's, then the built-in default; blank means unset. Header, metrics and notice stay.
* **trip** in ``enforce`` mode: a fence on the root session (a server-internal label, so it
  survives a restart) refuses new messages, scheduled prompts and the ``request`` and
  ``tool_call`` policy phases; the session and its active sub-agents are interrupted. A message
  another session sends (``sys_session_message``) and a session subscription notice are not
  refused: each is saved, and delivered once the fence is lifted or expires. A message is dropped
  if it has expired by then or its sender has been closed, archived or has failed. A per-user trip cuts only the highest-burning active roots, until the rest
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

## The owner's side: Inbox card, resume, snooze and settings

* **Inbox card.** When a session warns, is interrupted and fenced, or escalates to a hard stop, the
  server posts one card to the **session owner's** Inbox (no admin copy): the session, the observed
  level against the limit (`$6.20 in 10m > $5.00`), the top contributing sub-sessions, the last five
  tool calls and an escalation status (`Warning`, `Interrupted & fenced`, `Escalated — session
  stopped`). Later steps of the same incident rewrite that card in place (and show it as unread
  again) instead of adding another. It carries **Resume & Snooze** (`30m`, `2h`, `this session`)
  and **Hard Stop Now** buttons; a session that is open shows the same controls in a banner. The
  card appears wherever the Inbox does (the `user_inbox` feature, on by default); the banner does not
  depend on it.
  The cards are server-posted Inbox items, outside the agent's per-session Inbox allowance.
* **Routes** (owner only; the session's own runner credentials are refused with 403, so an agent can
  never un-fence or snooze itself, or loosen its limits):
  * `POST /v1/circuit-breaker/trips/{trip_id}/resume` `{"snooze_duration": "30m" | "2h" | "session"}`
    lifts the fence and snoozes new trips on the session (`session` lasts until the session is
    deleted, at most 7 days). `trip_id` is the root session id.
  * `POST /v1/circuit-breaker/trips/{trip_id}/stop` hard-stops a fenced session at once.
  * `DELETE /v1/circuit-breaker/snoozes/{trip_id}` ends a snooze.
  * `GET /v1/circuit-breaker/status` lists your fenced sessions, snoozes and effective limits.
  * `GET`/`PUT /v1/settings/circuit-breaker` read and save your own limits and mode.
* **Your own limits.** A user may set their own limits per signal (a number, or `off`) and prefer
  `audit` or `enforce` for their sessions; they live in the `preferences` table and are cached
  in memory. With `enforce_ceiling: true` (the default when the server authenticates several
  users) a user can only **tighten** the server's limits and cannot downgrade `enforce` to
  `audit`; with `enforce_ceiling: false` (the default for a personal server) they can tune or
  disable them freely. The Circuit Breaker section of Settings edits all of this.
* **Tree budgets.** For a known-expensive task the owner can approve a *budget* on a session's spawn
  tree: a higher session-scope USD limit (token limits scale by the same factor) or an exemption from
  the session-scope limits, lasting 30m to 24h. Descendants inherit it because the breaker measures a
  tree under its root. A limit must exceed the current one and is at most 20x it; an exemption always
  has an expiry. User-wide limits and the retry-loop check are never relaxed.
  * `PUT`/`DELETE` `/v1/circuit-breaker/budgets/{session_id}` set (`{"limit_usd": 15}`,
    `{"multiplier": 3}` or `{"exempt": true}`, plus `"ttl": "30m"|"2h"|"8h"|"24h"`) or end it;
    `GET` reads it, and `/status` lists active ones. `POST .../trips/{id}/resume` also takes
    `{"budget": {...}}` to lift a fence and raise the limit in one step (no snooze is applied).
  * Owner only: an agent's runner credentials get 403, and the `omnigent.burn_rate_budget` label
    cannot be set by clients, so an agent can never raise its own limit.
  * Each grant and revoke is a `session.circuit_breaker` event (`budget_grant` / `budget_revoke`)
    and a counter, and the label records who approved it and when it ends. The Web UI shows the
    budget above the composer (with Revoke), offers "Set burn-rate budget" up front, and adds
    "Resume & raise limit" buttons to the fence banner and Inbox card.
* The switch stays `burn_rate_circuit_breaker` in the server config: a user's preference can make
  their sessions stricter than the server's `mode`, but nothing runs while the server's `mode` is `off`.
