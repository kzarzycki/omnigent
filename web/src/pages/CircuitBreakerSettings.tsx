import { useCallback, useEffect, useId, useRef, useState } from "react";
import { CircuitBreakerControls } from "@/components/blocks/CircuitBreakerControls";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Switch } from "@/components/ui/switch";
import { Textarea } from "@/components/ui/textarea";
import {
  clearSnooze,
  getCircuitBreakerSettings,
  getCircuitBreakerStatus,
  saveCircuitBreakerSettings,
  type BreakerMode,
  type BreakerScope,
  type CircuitBreakerOverrideInput,
  type CircuitBreakerSettings as Settings,
  type CircuitBreakerStatus,
  type ThresholdMap,
} from "@/lib/circuitBreakerApi";
import { formatUntil, signalLabel } from "@/lib/circuitBreakerFormat";
import { Link } from "@/lib/routing";

const SCOPES: readonly BreakerScope[] = ["session", "user"];

const SCOPE_TITLES: Record<BreakerScope, string> = {
  session: "This session & its sub-agents",
  user: "All my sessions together",
};

const SCOPE_SIGNALS: Record<BreakerScope, readonly string[]> = {
  session: ["usd", "weighted_tokens", "raw_tokens"],
  user: ["usd", "weighted_tokens", "raw_tokens", "quota_velocity_percent"],
};

const SIGNAL_LABELS: Record<string, string> = {
  usd: "Spend (USD)",
  weighted_tokens: "Weighted tokens",
  raw_tokens: "Raw tokens",
  quota_velocity_percent: "Quota velocity (% of quota)",
};

const SIGNAL_DESCRIPTIONS: Record<string, string> = {
  usd: "Money spent on model calls.",
  weighted_tokens:
    "Tokens counted by cost: output and cache tokens are weighted differently from plain input.",
  raw_tokens: "Every token, input and output, counted one-for-one.",
  quota_velocity_percent:
    "How fast you are using up your plan's usage quota, as a % of that quota.",
};

const MODE_DESCRIPTION =
  "Audit only alerts you and never interrupts. Enforce warns first, then interrupts and fences the session.";

const DEFAULT_WINDOW_SECONDS = 600;

/** The most characters the server accepts in a warning prompt. */
const WARN_PROMPT_MAX_CHARS = 1000;

/** The window as words ("10 minutes") and as a short unit ("10m"). */
function describeWindow(seconds: number): { long: string; short: string } {
  const units: [number, string, string][] = [
    [86_400, "day", "d"],
    [3_600, "hour", "h"],
    [60, "minute", "m"],
  ];
  for (const [size, name, abbr] of units) {
    if (seconds >= size && seconds % size === 0) {
      const n = seconds / size;
      return { long: `${n} ${name}${n === 1 ? "" : "s"}`, short: `${n}${abbr}` };
    }
  }
  return { long: `${seconds} seconds`, short: `${seconds}s` };
}

const CEILING_HINT =
  "Your administrator only allows tightening: limits can't exceed the server value.";

type ModeChoice = "follow" | BreakerMode;

/** What the form holds per scope and signal: the limit text ("" follows the server) and the Off toggle. */
interface FormState {
  mode: ModeChoice;
  limits: Record<BreakerScope, Record<string, string>>;
  off: Record<BreakerScope, Record<string, boolean>>;
  /** The user's own warning guidance; blank follows the server. */
  warnPrompt: string;
}

function labelOf(signal: string): string {
  return SIGNAL_LABELS[signal] ?? signalLabel(signal);
}

/** A limit as the hints show it; `null` and missing mean the signal is off. */
function formatLimit(signal: string, value: number | null | undefined): string {
  if (value === null || value === undefined) return "off";
  if (signal === "usd") return `$${value}`;
  if (signal === "quota_velocity_percent") return `${value}%`;
  return value.toLocaleString("en-US");
}

function formFromSettings(settings: Settings): FormState {
  const form: FormState = {
    mode: settings.mode ?? "follow",
    limits: { session: {}, user: {} },
    off: { session: {}, user: {} },
    warnPrompt: settings.warn_prompt ?? "",
  };
  for (const scope of SCOPES) {
    for (const signal of SCOPE_SIGNALS[scope]) {
      const override = settings.overrides[scope]?.[signal];
      form.limits[scope][signal] = typeof override === "number" ? String(override) : "";
      form.off[scope][signal] = override === null;
    }
  }
  return form;
}

type Update = Parameters<typeof saveCircuitBreakerSettings>[0];

/**
 * The PUT body for a form, or the signals whose text is not a non-negative
 * number. Blank follows the server and sends no key; Off sends `"off"`.
 */
function updateFromForm(form: FormState): { update: Update } | { invalid: string[] } {
  const overrides: Update["overrides"] = {};
  const invalid: string[] = [];
  for (const scope of SCOPES) {
    const entries: Record<string, CircuitBreakerOverrideInput> = {};
    for (const signal of SCOPE_SIGNALS[scope]) {
      if (form.off[scope][signal]) {
        entries[signal] = "off";
        continue;
      }
      const text = form.limits[scope][signal].trim();
      if (text === "") continue;
      const value = Number(text);
      if (!Number.isFinite(value) || value < 0) {
        invalid.push(`${SCOPE_TITLES[scope]}: ${labelOf(signal)}`);
        continue;
      }
      entries[signal] = value;
    }
    if (Object.keys(entries).length > 0) overrides[scope] = entries;
  }
  if (invalid.length > 0) return { invalid };
  const warnPrompt = form.warnPrompt.trim();
  return {
    update: {
      mode: form.mode === "follow" ? null : form.mode,
      overrides,
      warn_prompt: warnPrompt === "" ? null : warnPrompt,
    },
  };
}

function errorMessage(error: unknown): string {
  return error instanceof Error && error.message ? error.message : "The request failed.";
}

interface LimitRowProps {
  scope: BreakerScope;
  signal: string;
  server: ThresholdMap;
  effective: ThresholdMap;
  ceiling: boolean;
  windowShort: string;
  limit: string;
  off: boolean;
  disabled: boolean;
  onLimit: (text: string) => void;
  onOff: (off: boolean) => void;
}

function LimitRow({
  scope,
  signal,
  server,
  effective,
  ceiling,
  windowShort,
  limit,
  off,
  disabled,
  onLimit,
  onOff,
}: LimitRowProps) {
  const labelId = useId();
  const hintId = useId();
  const serverValue = server[signal];
  const label = labelOf(signal);
  return (
    <div
      className="flex flex-wrap items-center justify-between gap-x-6 gap-y-2"
      data-testid={`circuit-breaker-limit-${scope}-${signal}`}
    >
      <div className="min-w-0 flex-1">
        <div id={labelId} className="text-ui">
          {label}
        </div>
        <div
          className="text-sm text-muted-foreground"
          data-testid={`circuit-breaker-description-${signal}`}
        >
          {SIGNAL_DESCRIPTIONS[signal] ?? ""}
        </div>
        <div id={hintId} className="text-sm text-muted-foreground">
          <span data-testid="circuit-breaker-server-hint">
            Server: {formatLimit(signal, serverValue)} per {windowShort}
          </span>
          {" · "}
          <span data-testid="circuit-breaker-effective">
            Effective: {formatLimit(signal, effective[signal])} per {windowShort}
          </span>
        </div>
      </div>
      <div className="flex shrink-0 items-center gap-3">
        <Input
          type="number"
          inputMode="decimal"
          min={0}
          step="any"
          // Under a ceiling a limit above the server's would be refused.
          max={ceiling && typeof serverValue === "number" ? serverValue : undefined}
          placeholder="Follow server"
          className="h-9 w-36"
          value={limit}
          disabled={disabled || off}
          aria-labelledby={labelId}
          aria-describedby={hintId}
          data-testid={`circuit-breaker-input-${scope}-${signal}`}
          onChange={(event) => onLimit(event.target.value)}
          componentId={`settings.circuit_breaker.${scope}.${signal}`}
        />
        <label className="flex items-center gap-1.5 text-sm text-muted-foreground">
          Off
          <Switch
            size="sm"
            checked={off}
            // A ceiling lets the user tighten a limit, never switch it off.
            disabled={disabled || ceiling}
            aria-label={`${SCOPE_TITLES[scope]}: ${label} off`}
            data-testid={`circuit-breaker-off-${scope}-${signal}`}
            onCheckedChange={onOff}
            componentId={`settings.circuit_breaker.${scope}.${signal}.off`}
          />
        </label>
      </div>
    </div>
  );
}

/**
 * The Settings "Circuit Breaker" section: the limits that apply, the viewer's
 * own overrides and mode, the sessions the breaker fenced, and active snoozes.
 */
export function CircuitBreakerSettings() {
  const [settings, setSettings] = useState<Settings | null>(null);
  const [status, setStatus] = useState<CircuitBreakerStatus | null>(null);
  const [form, setForm] = useState<FormState | null>(null);
  const [loadFailed, setLoadFailed] = useState(false);
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);
  const [saved, setSaved] = useState(false);
  const [listError, setListError] = useState<string | null>(null);
  const [clearing, setClearing] = useState<string | null>(null);
  const modeId = useId();
  const warnPromptId = useId();
  const mountedRef = useRef(false);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const load = useCallback(async () => {
    setLoadFailed(false);
    try {
      const [nextSettings, nextStatus] = await Promise.all([
        getCircuitBreakerSettings(),
        getCircuitBreakerStatus(),
      ]);
      if (!mountedRef.current) return;
      setSettings(nextSettings);
      setStatus(nextStatus);
      setForm(formFromSettings(nextSettings));
    } catch {
      if (mountedRef.current) setLoadFailed(true);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  /** Re-read the fenced and snoozed lists after an action on them. */
  const refreshStatus = useCallback(async () => {
    try {
      const next = await getCircuitBreakerStatus();
      if (mountedRef.current) setStatus(next);
    } catch (error) {
      if (mountedRef.current) setListError(errorMessage(error));
    }
  }, []);

  if (settings === null || status === null || form === null) {
    return loadFailed ? (
      <div className="flex items-center justify-between gap-3">
        <span className="text-sm text-muted-foreground" role="alert">
          Couldn't load the circuit breaker settings.
        </span>
        <Button
          variant="outline"
          size="sm"
          onClick={() => void load()}
          componentId="settings.circuit_breaker.retry"
        >
          Retry
        </Button>
      </div>
    ) : (
      <p className="text-sm text-muted-foreground">Loading circuit breaker settings…</p>
    );
  }

  const editForm = (change: (draft: FormState) => FormState) => {
    setSaved(false);
    setForm(change(form));
  };

  const save = async () => {
    const result = updateFromForm(form);
    if ("invalid" in result) {
      setSaveError(`Enter a number of 0 or more for: ${result.invalid.join(", ")}.`);
      return;
    }
    setSaving(true);
    setSaveError(null);
    setSaved(false);
    try {
      const next = await saveCircuitBreakerSettings(result.update);
      if (!mountedRef.current) return;
      setSettings(next);
      setForm(formFromSettings(next));
      setSaved(true);
    } catch (error) {
      if (mountedRef.current) setSaveError(errorMessage(error));
    } finally {
      if (mountedRef.current) setSaving(false);
    }
  };

  const clear = async (tripId: string) => {
    setClearing(tripId);
    setListError(null);
    try {
      await clearSnooze(tripId);
    } catch (error) {
      if (mountedRef.current) setListError(errorMessage(error));
    }
    await refreshStatus();
    if (mountedRef.current) setClearing(null);
  };

  const window = describeWindow(settings.window_seconds ?? DEFAULT_WINDOW_SECONDS);
  const auditBlocked = settings.ceiling && settings.server_mode === "enforce";

  return (
    <div className="flex flex-col gap-6" data-testid="circuit-breaker-settings">
      <p className="text-sm text-muted-foreground">
        The circuit breaker watches how fast your sessions burn money and tokens. It warns first,
        then interrupts and fences a session that keeps burning past a limit. Limits are measured
        over a rolling <span data-testid="circuit-breaker-window">{window.long}</span> window. Leave
        a limit blank to follow the server.
      </p>

      {SCOPES.map((scope) => (
        <section
          key={scope}
          aria-label={SCOPE_TITLES[scope]}
          className="flex flex-col gap-3"
          data-testid={`circuit-breaker-scope-${scope}`}
        >
          <h3 className="text-ui font-medium">{SCOPE_TITLES[scope]}</h3>
          {SCOPE_SIGNALS[scope].map((signal) => (
            <LimitRow
              key={signal}
              scope={scope}
              signal={signal}
              server={settings.server[scope]}
              effective={settings.effective[scope]}
              ceiling={settings.ceiling}
              windowShort={window.short}
              limit={form.limits[scope][signal]}
              off={form.off[scope][signal]}
              disabled={saving}
              onLimit={(text) =>
                editForm((draft) => ({
                  ...draft,
                  limits: { ...draft.limits, [scope]: { ...draft.limits[scope], [signal]: text } },
                }))
              }
              onOff={(off) =>
                editForm((draft) => ({
                  ...draft,
                  off: { ...draft.off, [scope]: { ...draft.off[scope], [signal]: off } },
                }))
              }
            />
          ))}
        </section>
      ))}
      {settings.ceiling && (
        <p className="text-sm text-muted-foreground" data-testid="circuit-breaker-ceiling-hint">
          {CEILING_HINT}
        </p>
      )}

      <div className="flex flex-wrap items-center justify-between gap-x-6 gap-y-2">
        <div className="min-w-0 flex-1">
          <label htmlFor={modeId} className="text-ui">
            Mode
          </label>
          <div
            className="text-sm text-muted-foreground"
            data-testid="circuit-breaker-mode-description"
          >
            {MODE_DESCRIPTION}
          </div>
          <div className="text-sm text-muted-foreground">
            Server: {settings.server_mode === "enforce" ? "Enforce" : "Audit only"} · Effective:{" "}
            {settings.effective_mode === "enforce" ? "Enforce" : "Audit only"}
          </div>
        </div>
        <select
          id={modeId}
          value={form.mode}
          disabled={saving}
          onChange={(event) =>
            editForm((draft) => ({ ...draft, mode: event.target.value as ModeChoice }))
          }
          className="h-9 rounded-lg border border-input bg-transparent px-2.5 text-ui outline-none focus-visible:border-ring focus-visible:ring-3 focus-visible:ring-ring/50 disabled:opacity-50"
        >
          <option value="follow">Follow server</option>
          <option value="audit" disabled={auditBlocked}>
            Audit only
          </option>
          <option value="enforce">Enforce</option>
        </select>
      </div>

      <div className="flex flex-col gap-2" data-testid="circuit-breaker-warn-prompt">
        <label htmlFor={warnPromptId} className="text-ui">
          Warning prompt
        </label>
        <div className="text-sm text-muted-foreground">
          What your sessions are told when they near a limit, after the metric summary. Leave blank
          to{" "}
          {settings.server_warn_prompt ? "follow the server's prompt" : "use the built-in default"}.
        </div>
        <Textarea
          id={warnPromptId}
          rows={3}
          maxLength={WARN_PROMPT_MAX_CHARS}
          placeholder={settings.server_warn_prompt ?? settings.default_warn_prompt ?? ""}
          value={form.warnPrompt}
          disabled={saving}
          data-testid="circuit-breaker-warn-prompt-input"
          onChange={(event) => editForm((draft) => ({ ...draft, warnPrompt: event.target.value }))}
          componentId="settings.circuit_breaker.warn_prompt"
        />
      </div>

      <div className="flex flex-wrap items-center gap-3">
        <Button
          size="sm"
          disabled={saving}
          onClick={() => void save()}
          componentId="settings.circuit_breaker.save"
        >
          {saving ? "Saving…" : "Save"}
        </Button>
        {saved && (
          <span role="status" className="text-sm text-muted-foreground">
            Saved
          </span>
        )}
        {saveError !== null && (
          <span role="alert" className="text-sm text-destructive">
            {saveError}
          </span>
        )}
      </div>

      <section aria-label="Fenced sessions" className="flex flex-col gap-3">
        <h3 className="text-ui font-medium">Fenced sessions</h3>
        {status.trips.length === 0 ? (
          <p className="text-sm text-muted-foreground">No sessions are fenced.</p>
        ) : (
          <ul className="flex flex-col gap-3">
            {status.trips.map((trip) => (
              <li
                key={trip.trip_id}
                className="flex flex-col gap-2 rounded-lg border border-border p-3"
                data-testid="circuit-breaker-trip"
              >
                <div className="min-w-0 text-ui">
                  <Link
                    to={`/c/${encodeURIComponent(trip.trip_id)}`}
                    componentId="settings.circuit_breaker.open_session"
                    className="font-medium underline underline-offset-2"
                  >
                    {trip.session_title || trip.trip_id}
                  </Link>
                  <p className="text-sm text-muted-foreground">{trip.reason}</p>
                </div>
                <CircuitBreakerControls
                  tripId={trip.trip_id}
                  showHardStop
                  onResolved={() => void refreshStatus()}
                  componentIdPrefix="settings.circuit_breaker.trip"
                />
              </li>
            ))}
          </ul>
        )}
      </section>

      <section aria-label="Active snoozes" className="flex flex-col gap-3">
        <h3 className="text-ui font-medium">Active snoozes</h3>
        {status.snoozes.length === 0 ? (
          <p className="text-sm text-muted-foreground">No active snoozes.</p>
        ) : (
          <ul className="flex flex-col gap-2">
            {status.snoozes.map((snooze) => (
              <li
                key={snooze.trip_id}
                className="flex flex-wrap items-center justify-between gap-3"
                data-testid="circuit-breaker-snooze"
              >
                <span className="min-w-0 text-ui">
                  <Link
                    to={`/c/${encodeURIComponent(snooze.trip_id)}`}
                    componentId="settings.circuit_breaker.open_snoozed_session"
                    className="font-medium underline underline-offset-2"
                  >
                    {snooze.session_title || snooze.trip_id}
                  </Link>
                  <span className="text-sm text-muted-foreground">
                    {" "}
                    · snoozed until {formatUntil(snooze.until)}
                  </span>
                </span>
                <Button
                  variant="outline"
                  size="xs"
                  disabled={clearing !== null}
                  onClick={() => void clear(snooze.trip_id)}
                  componentId="settings.circuit_breaker.clear_snooze"
                >
                  Clear snooze
                </Button>
              </li>
            ))}
          </ul>
        )}
      </section>
      {listError !== null && (
        <p role="alert" className="text-sm text-destructive">
          {listError}
        </p>
      )}
    </div>
  );
}
