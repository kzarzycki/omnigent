import { useEffect, useState } from "react";
import { SettingsLabel } from "@/components/SettingsLabel";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Switch } from "@/components/ui/switch";
import { Textarea } from "@/components/ui/textarea";
import { useCircuitBreakerAdmin } from "@/hooks/useCircuitBreakerAdmin";
import type {
  AdminBreakerConfig,
  AdminCircuitBreaker,
  AdminCircuitBreakerUpdate,
} from "@/lib/circuitBreakerApi";
import { CIRCUIT_BREAKER_ADMIN_ENTRY } from "@/pages/settings/search/catalog/admin";
import { settingsControlProps } from "@/pages/settings/search/settingsControl";
import { settingsOverlayProps } from "@/pages/settings/search/settingsOwnership";
import { SettingsEntryLabel, SettingsItem } from "@/pages/settings/search/SettingsItem";

type Mode = AdminBreakerConfig["mode"];
type Part = Exclude<
  keyof typeof CIRCUIT_BREAKER_ADMIN_ENTRY.parts,
  "window" | "ceiling" | "warn-prompt" | "save" | "reset" | "retry"
>;

const MODES: { id: Mode; label: string; description: string }[] = [
  { id: "off", label: "Off", description: "Nothing is measured and no session is ever stopped." },
  {
    id: "audit",
    label: "Audit (alert only)",
    description:
      "Sessions and users that pass a limit raise an alert in the owner's Inbox. Nothing is stopped. A good way to calibrate the limits.",
  },
  {
    id: "enforce",
    label: "Enforce (interrupt & fence)",
    description:
      "A session that passes a limit is interrupted and fenced: it can't run again until its owner resumes it, and is stopped if it keeps going.",
  },
];

/** The limit fields: the part naming each, its scope and signal in the API, and its unit. */
const LIMITS: {
  part: Part;
  scope: "session" | "user";
  signal: string;
  title: string;
  unit: string;
}[] = [
  { part: "session-usd", scope: "session", signal: "usd", title: "Spend (USD)", unit: "$" },
  {
    part: "session-weighted-tokens",
    scope: "session",
    signal: "weighted_tokens",
    title: "Weighted tokens",
    unit: "",
  },
  {
    part: "session-raw-tokens",
    scope: "session",
    signal: "raw_tokens",
    title: "Raw tokens",
    unit: "",
  },
  { part: "user-usd", scope: "user", signal: "usd", title: "Spend (USD)", unit: "$" },
  {
    part: "user-weighted-tokens",
    scope: "user",
    signal: "weighted_tokens",
    title: "Weighted tokens",
    unit: "",
  },
  { part: "user-raw-tokens", scope: "user", signal: "raw_tokens", title: "Raw tokens", unit: "" },
  {
    part: "user-quota-velocity",
    scope: "user",
    signal: "quota_velocity_percent",
    title: "Quota velocity (%)",
    unit: "%",
  },
];

const SCOPES = {
  session: {
    title: "Session limits",
    description:
      "Per session, counting its sub-agents, over the rolling window. Leave a field blank to switch that limit off.",
  },
  user: {
    title: "User limits",
    description:
      "Per user, across all of their sessions together, over the rolling window. Leave a field blank to switch that limit off. Quota velocity is the share of the user's provider quota used in the window.",
  },
} as const;

/** What the fields hold: text, so a half-typed number survives. A blank limit is off. */
interface Form {
  mode: Mode;
  windowMinutes: string;
  ceiling: boolean;
  limits: Record<string, string>;
  /** The custom warning guidance; blank uses the built-in default. */
  warnPrompt: string;
}

/** The most characters the server accepts in a warning prompt. */
const WARN_PROMPT_MAX_CHARS = 1000;

const limitKey = (scope: string, signal: string) => `${scope}.${signal}`;

function formOf(config: AdminBreakerConfig): Form {
  const limits: Record<string, string> = {};
  for (const { scope, signal } of LIMITS) {
    const value = config[scope][signal];
    limits[limitKey(scope, signal)] = typeof value === "number" ? String(value) : "";
  }
  return {
    mode: config.mode,
    windowMinutes: String(config.window_seconds / 60),
    ceiling: config.enforce_ceiling,
    limits,
    warnPrompt: config.warn_prompt ?? "",
  };
}

function sameForm(a: Form, b: Form): boolean {
  return (
    a.mode === b.mode &&
    a.windowMinutes.trim() === b.windowMinutes.trim() &&
    a.ceiling === b.ceiling &&
    a.warnPrompt.trim() === b.warnPrompt.trim() &&
    LIMITS.every(({ scope, signal }) => {
      const key = limitKey(scope, signal);
      return a.limits[key].trim() === b.limits[key].trim();
    })
  );
}

/** The body to save, or what is wrong with the form. */
export function updateOf(
  form: Form,
  bounds: { min: number; max: number },
): { update: AdminCircuitBreakerUpdate } | { errors: string[] } {
  const errors: string[] = [];
  const minutes = Number(form.windowMinutes);
  const minMinutes = bounds.min / 60;
  const maxMinutes = bounds.max / 60;
  if (
    form.windowMinutes.trim() === "" ||
    !Number.isFinite(minutes) ||
    minutes < minMinutes ||
    minutes > maxMinutes
  ) {
    errors.push(`Rolling window must be between ${minMinutes} and ${maxMinutes} minutes.`);
  }
  const session: Record<string, number | null> = {};
  const user: Record<string, number | null> = {};
  for (const { scope, signal, title } of LIMITS) {
    const text = form.limits[limitKey(scope, signal)].trim();
    const target = scope === "session" ? session : user;
    if (text === "") {
      target[signal] = null;
      continue;
    }
    const value = Number(text);
    if (!Number.isFinite(value) || value <= 0) {
      errors.push(`${SCOPES[scope].title}: ${title} must be a positive number, or blank for off.`);
      continue;
    }
    target[signal] = value;
  }
  if (errors.length > 0) return { errors };
  return {
    update: {
      mode: form.mode,
      window_seconds: Math.round(minutes * 60),
      enforce_ceiling: form.ceiling,
      session,
      user,
      warn_prompt: form.warnPrompt.trim() === "" ? null : form.warnPrompt.trim(),
    },
  };
}

function describeLimit(signal: string, value: number | null | undefined): string {
  if (value === null || value === undefined) return "off";
  if (signal === "usd") return `$${value}`;
  if (signal === "quota_velocity_percent") return `${value}%`;
  return value.toLocaleString("en-US");
}

function source(data: AdminCircuitBreaker): string {
  return data.overridden
    ? "Using the values saved here instead of the server config."
    : "Using the server config (burn_rate_circuit_breaker).";
}

/**
 * Admin controls for the server-wide burn-rate circuit breaker: mode, rolling window, ceiling and
 * the session and user limits. Saving applies to the running breaker at once; Reset deletes the
 * saved values so the server config applies again. Render only for admins on a server that
 * offers the breaker.
 */
export function CircuitBreakerAdminControls() {
  const { query, save, reset } = useCircuitBreakerAdmin(true);
  const data = query.data;
  const [form, setForm] = useState<Form | null>(null);
  const [errors, setErrors] = useState<string[]>([]);
  const [notice, setNotice] = useState<string | null>(null);
  // Start from the live setting; keep edits until they are saved or reset.
  useEffect(() => {
    if (data && form === null) setForm(formOf(data.effective));
  }, [data, form]);
  const pending = save.isPending || reset.isPending;
  const dirty = data !== undefined && form !== null && !sameForm(form, formOf(data.effective));
  const mode = MODES.find((option) => option.id === form?.mode);

  function edit(change: Partial<Form>) {
    if (form === null) return;
    setForm({ ...form, ...change });
    setErrors([]);
    setNotice(null);
  }

  function submit() {
    if (!data || form === null) return;
    const result = updateOf(form, {
      min: data.min_window_seconds,
      max: data.max_window_seconds,
    });
    if ("errors" in result) {
      setErrors(result.errors);
      return;
    }
    setErrors([]);
    save.mutate(result.update, {
      onSuccess: (next) => {
        setForm(formOf(next.effective));
        setNotice("Saved. The new setting applies now.");
      },
    });
  }

  function restore() {
    reset.mutate(undefined, {
      onSuccess: (next) => {
        setForm(formOf(next.effective));
        setErrors([]);
        setNotice("Reset. The server config applies again.");
      },
    });
  }

  return (
    <SettingsItem entry={CIRCUIT_BREAKER_ADMIN_ENTRY} className="flex flex-col gap-5">
      <div className="flex flex-col gap-3 md:flex-row-reverse md:items-start md:gap-6">
        <Select
          value={form?.mode ?? data?.effective.mode ?? "off"}
          onValueChange={(value) => edit({ mode: value as Mode })}
          disabled={form === null || pending}
          componentId="settings.admin.circuit_breaker.mode"
          valueHasNoPii
        >
          <SelectTrigger
            {...settingsControlProps(CIRCUIT_BREAKER_ADMIN_ENTRY)}
            className="w-full shrink-0 md:w-64"
          >
            <SelectValue>{mode?.label ?? "Off"}</SelectValue>
          </SelectTrigger>
          <SelectContent
            {...settingsOverlayProps(CIRCUIT_BREAKER_ADMIN_ENTRY)}
            position="popper"
            align="end"
            className="w-72 max-w-[calc(100vw-2rem)]"
          >
            {MODES.map((option) => (
              <SelectItem key={option.id} value={option.id} textValue={option.label}>
                {option.label}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
        <div className="min-w-0 flex-1 md:pt-1">
          <SettingsEntryLabel
            entry={CIRCUIT_BREAKER_ADMIN_ENTRY}
            description={mode?.description ?? CIRCUIT_BREAKER_ADMIN_ENTRY.description}
          />
        </div>
      </div>
      {query.isError && (
        <div className="flex items-center gap-2">
          <p role="alert" className="text-ui text-destructive">
            {query.error.message}
          </p>
          <Button
            size="sm"
            variant="outline"
            {...settingsControlProps(CIRCUIT_BREAKER_ADMIN_ENTRY, "retry")}
            onClick={() => void query.refetch()}
            componentId="settings.admin.circuit_breaker.retry"
          >
            Retry
          </Button>
        </div>
      )}
      {data && form && (
        <>
          <div className="flex flex-col gap-4 border-t border-border pt-4">
            <div className="flex flex-wrap items-center justify-between gap-x-6 gap-y-2">
              <div className="min-w-0 flex-1">
                <div className="text-ui font-medium">Rolling window</div>
                <div className="text-sm text-muted-foreground">{`How far back spend and tokens are counted, in minutes (${data.min_window_seconds / 60} to ${data.max_window_seconds / 60}). Server config: ${data.defaults.window_seconds / 60}.`}</div>
              </div>
              <Input
                {...settingsControlProps(CIRCUIT_BREAKER_ADMIN_ENTRY, "window")}
                type="number"
                inputMode="decimal"
                min={data.min_window_seconds / 60}
                max={data.max_window_seconds / 60}
                step="any"
                className="h-9 w-36"
                value={form.windowMinutes}
                disabled={pending}
                onChange={(event) => edit({ windowMinutes: event.target.value })}
                componentId="settings.admin.circuit_breaker.window"
              />
            </div>
            <div className="flex flex-wrap items-center justify-between gap-x-6 gap-y-2">
              <SettingsLabel
                label="Enforce ceiling"
                description="Users can only tighten these limits for their own sessions, never loosen or switch them off."
              />
              <Switch
                {...settingsControlProps(CIRCUIT_BREAKER_ADMIN_ENTRY, "ceiling")}
                checked={form.ceiling}
                disabled={pending}
                onCheckedChange={(checked) => edit({ ceiling: checked })}
                componentId="settings.admin.circuit_breaker.ceiling"
              />
            </div>
          </div>
          {(["session", "user"] as const).map((scope) => (
            <div key={scope} className="flex flex-col gap-3 border-t border-border pt-4">
              <div>
                <div className="text-ui font-medium">{SCOPES[scope].title}</div>
                <div className="text-sm text-muted-foreground">{SCOPES[scope].description}</div>
              </div>
              {LIMITS.filter((limit) => limit.scope === scope).map(
                ({ part, signal, title, unit }) => (
                  <div
                    key={part}
                    className="flex flex-wrap items-center justify-between gap-x-6 gap-y-1"
                  >
                    <div className="min-w-0 flex-1">
                      <div className="text-ui">{title}</div>
                      <div className="text-sm text-muted-foreground">
                        Server config: {describeLimit(signal, data.defaults[scope][signal])}
                      </div>
                    </div>
                    <Input
                      {...settingsControlProps(CIRCUIT_BREAKER_ADMIN_ENTRY, part)}
                      type="number"
                      inputMode="decimal"
                      min={0}
                      step="any"
                      placeholder="Off"
                      className="h-9 w-36"
                      value={form.limits[limitKey(scope, signal)]}
                      disabled={pending}
                      data-unit={unit}
                      onChange={(event) =>
                        edit({
                          limits: {
                            ...form.limits,
                            [limitKey(scope, signal)]: event.target.value,
                          },
                        })
                      }
                      componentId={`settings.admin.circuit_breaker.${scope}.${signal}`}
                    />
                  </div>
                ),
              )}
            </div>
          ))}
          <div className="flex flex-col gap-2 border-t border-border pt-4">
            <SettingsLabel
              label="Warning prompt"
              description="What a session is told when it nears a limit, after the metric summary. Leave blank for the built-in token-efficiency guidance. Users can set their own."
            />
            <Textarea
              {...settingsControlProps(CIRCUIT_BREAKER_ADMIN_ENTRY, "warn-prompt")}
              rows={3}
              maxLength={WARN_PROMPT_MAX_CHARS}
              placeholder={data.default_warn_prompt ?? ""}
              value={form.warnPrompt}
              disabled={pending}
              onChange={(event) => edit({ warnPrompt: event.target.value })}
              componentId="settings.admin.circuit_breaker.warn_prompt"
            />
          </div>
          <div className="flex flex-col gap-2 border-t border-border pt-4">
            <div className="flex flex-wrap items-center gap-2">
              <Button
                size="sm"
                disabled={pending || !dirty}
                {...settingsControlProps(CIRCUIT_BREAKER_ADMIN_ENTRY, "save")}
                onClick={submit}
                componentId="settings.admin.circuit_breaker.save"
              >
                Save
              </Button>
              <Button
                size="sm"
                variant="outline"
                disabled={pending || !data.overridden}
                {...settingsControlProps(CIRCUIT_BREAKER_ADMIN_ENTRY, "reset")}
                onClick={restore}
                componentId="settings.admin.circuit_breaker.reset"
              >
                Reset to server config
              </Button>
              <span className="text-sm text-muted-foreground">{source(data)}</span>
            </div>
            {notice && (
              <p role="status" className="text-sm text-muted-foreground">
                {notice}
              </p>
            )}
            {errors.length > 0 && (
              <ul role="alert" className="list-disc pl-5 text-ui text-destructive">
                {errors.map((error) => (
                  <li key={error}>{error}</li>
                ))}
              </ul>
            )}
            {(save.isError || reset.isError) && (
              <p role="alert" className="text-ui text-destructive">
                {(save.error ?? reset.error)?.message}
              </p>
            )}
          </div>
        </>
      )}
    </SettingsItem>
  );
}
