import { useEffect, useReducer, useState } from "react";
import { ArrowUpCircleIcon, Loader2Icon } from "lucide-react";
import {
  useHosts,
  useUpdateHost,
  type Host,
  type HostUpdate,
  type HostUpdateChanges,
  type HostUpdateProgress,
} from "@/hooks/useHosts";
import { cn } from "@/lib/utils";
import { CommandCopyButton } from "./ArcaShutdownBanner";

// Tab-local fallback keeps "Not now" working when localStorage throws, as in private mode.
const unavailableStorage = new Map<string, string>();

function dismissalKey(host: Host): string {
  return `omnigent:host-update:dismissed:${host.host_id}`;
}

function dateKey(now: Date): string {
  return `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, "0")}-${String(now.getDate()).padStart(2, "0")}`;
}

// A dismissal holds for one target build on one day, so the nudge returns
// tomorrow and whenever the server moves ahead again.
function dismissalValue(update: HostUpdate, now: Date): string {
  return `${update.target}@${dateKey(now)}`;
}

function isDismissed(host: Host, update: HostUpdate): boolean {
  const key = dismissalKey(host);
  const expected = dismissalValue(update, new Date());
  try {
    return (unavailableStorage.get(key) ?? localStorage.getItem(key)) === expected;
  } catch {
    return unavailableStorage.get(key) === expected;
  }
}

export interface OutdatedHost {
  host: Host;
  update: HostUpdate;
}

// An updater that restarts the host drops it for a while: the server then lists no
// update for it. An update remembered here, clicked or automatic, keeps the banner on "Updating" meanwhile.
const AWAITING_RECONNECT_MS = 15 * 60_000;
const awaitingReconnect = new Map<string, { update: HostUpdate; at: number }>();

const UPDATING: HostUpdateProgress = { state: "updating", message: "", exit_code: null };

/** The session's host and the update it needs, while it runs a build the server doesn't want. */
export function useOutdatedHost(hostId: string | null | undefined) {
  const { data: hosts, refetch } = useHosts({ enabled: Boolean(hostId) });
  const [, refresh] = useReducer((value: number) => value + 1, 0);
  const updateMutation = useUpdateHost(hostId ?? "");
  const host = hosts?.find((candidate) => candidate.host_id === hostId);
  const waiting = host ? awaitingReconnect.get(host.host_id) : undefined;
  const online = host?.status === "online";
  const update = online
    ? (host.update ?? null)
    : waiting && Date.now() - waiting.at < AWAITING_RECONNECT_MS
      ? { ...waiting.update, progress: UPDATING }
      : null;
  const settled = online && (!host.update || host.update.progress?.state !== "updating");
  const updating = update?.progress?.state === "updating";
  // Watch closely only while an update runs; the page-wide list refreshes each minute.
  useHosts({ enabled: Boolean(hostId) && updating, fastPoll: true });
  useEffect(() => {
    if (host && settled) awaitingReconnect.delete(host.host_id);
  }, [host, settled]);
  // An update the host started itself had no click to remember it.
  const running = online && updating ? host.update : null;
  useEffect(() => {
    if (host && running && !awaitingReconnect.has(host.host_id)) {
      awaitingReconnect.set(host.host_id, { update: running, at: Date.now() });
    }
  }, [host, running]);
  // A refusal belongs to the host that was clicked: forget it when the session moves.
  const resetUpdate = updateMutation.reset;
  useEffect(() => {
    resetUpdate?.();
  }, [hostId, resetUpdate]);
  return {
    outdated:
      host && update && (update.progress?.state === "updating" || !isDismissed(host, update))
        ? { host, update }
        : null,
    updating,
    updatePending: Boolean(updateMutation.isPending),
    // Once the click is accepted the progress line takes over from a stale refusal.
    updateError:
      !updating && updateMutation.error instanceof Error ? updateMutation.error.message : null,
    startUpdate({ host: target, update: targetUpdate }: OutdatedHost) {
      updateMutation.mutate(undefined, {
        onSuccess: () => {
          awaitingReconnect.set(target.host_id, { update: targetUpdate, at: Date.now() });
          void refetch();
        },
      });
    },
    dismissToday({ host: target, update: targetUpdate }: OutdatedHost) {
      const key = dismissalKey(target);
      const value = dismissalValue(targetUpdate, new Date());
      try {
        localStorage.setItem(key, value);
      } catch {
        unavailableStorage.set(key, value);
      }
      refresh();
    },
  };
}

/** The day the update becomes mandatory, in the viewer's locale, e.g. "Dec 15, 2026". */
function requiredFromLabel(isoDate: string): string {
  const date = new Date(isoDate);
  return Number.isNaN(date.getTime())
    ? isoDate
    : date.toLocaleDateString(undefined, { year: "numeric", month: "short", day: "numeric" });
}

// A host that updates itself says what the restart does on its own line under the buttons.
function bannerCopy(
  host: Host,
  update: HostUpdate,
  selfUpdates: boolean,
): { title: string; body: string } {
  const command = selfUpdates ? null : update.command;
  const current = update.current_label ?? update.current;
  const target = update.target_label ?? update.target;
  const how = command
    ? `Run this on ${host.name} to update it.`
    : `Update ${host.name} to continue.`;
  if (update.required) {
    return {
      title: `${host.name} must update to start new sessions.`,
      body: `It runs ${current}; this server requires ${update.minimum} or newer. ${how}${selfUpdates ? "" : " Running sessions are not affected."}`,
    };
  }
  if (update.minimum && update.required_from) {
    return {
      title: `${host.name} must update by ${requiredFromLabel(update.required_from)}.`,
      body: `It runs ${current}; from that date new sessions need ${update.minimum} or newer. ${how}${selfUpdates ? "" : " Running sessions will keep running."}`,
    };
  }
  return {
    title: `Omnigent ${target} is available for ${host.name}.`,
    body: `It runs ${current}. ${
      command
        ? `Run this on ${host.name} to get the latest fixes. Running sessions finish first.`
        : `Update ${host.name} to get the latest fixes.`
    }`,
  };
}

function plural(count: number, singular: string, pluralForm: string): string {
  return `${count} ${count === 1 ? singular : pluralForm}`;
}

function WhatsNew({ changes }: { changes: HostUpdateChanges }) {
  const groups: [string, string[]][] = [
    ["Features", changes.features],
    ["Fixes", changes.fixes],
  ];
  const summary = [
    changes.features.length > 0 && plural(changes.features.length, "feature", "features"),
    changes.fixes.length > 0 && plural(changes.fixes.length, "fix", "fixes"),
  ]
    .filter(Boolean)
    .join(", ");
  return (
    <details className="mt-1.5" data-testid="host-update-whats-new">
      <summary className="cursor-pointer font-medium">
        What&apos;s new <span className="font-normal text-muted-foreground">({summary})</span>
      </summary>
      {groups.map(
        ([label, lines]) =>
          lines.length > 0 && (
            <div key={label} className="mt-1">
              <p className="text-muted-foreground">
                {label} ({lines.length})
              </p>
              <ul className="list-disc pl-5">
                {lines.map((line) => (
                  <li key={line}>{line}</li>
                ))}
              </ul>
            </div>
          ),
      )}
    </details>
  );
}

export function HostUpdateBanner({
  outdated: { host, update },
  onDismiss,
  onUpdate,
  updateError = null,
  updatePending = false,
  hasPinnedAbove = false,
}: {
  outdated: OutdatedHost;
  onDismiss: () => void;
  /** Starts the host's own updater; offered only when the host reports one. */
  onUpdate?: () => void;
  /** Why the last click was refused or failed to reach the host. */
  updateError?: string | null;
  /** True while the click's request is in flight: a second click must not send another. */
  updatePending?: boolean;
  hasPinnedAbove?: boolean;
}) {
  const progress = update.progress ?? null;
  const updating = progress?.state === "updating";
  const canUpdate = Boolean(update.can_update && onUpdate);
  // A host that updates itself shows the command only behind "Or run it by hand".
  const inlineCommand = canUpdate ? null : update.command;
  const { title, body } = bannerCopy(host, update, canUpdate);
  // The host whose by-hand command is revealed: another host's banner starts hidden.
  const [manualCommandHost, setManualCommandHost] = useState<string | null>(null);
  const showManualCommand = manualCommandHost === host.host_id;
  const didNotUpdate = progress?.state === "failed" || progress?.state === "finished";
  const shownCommand = inlineCommand ?? (didNotUpdate && showManualCommand ? update.command : null);
  return (
    <div
      role="status"
      className={cn(
        "shrink-0 px-3 md:px-4",
        hasPinnedAbove ? "mt-1" : "chat-plan-accordion mt-14 md:mt-12",
      )}
    >
      <div className="mx-auto flex max-w-3xl items-start gap-2 rounded-lg border border-primary/30 bg-primary/10 px-3 py-2 text-foreground">
        <ArrowUpCircleIcon className="mt-0.5 size-3.5 shrink-0 text-primary" aria-hidden="true" />
        <div className="min-w-0 flex-1 text-ui">
          <p className="font-medium">{title}</p>
          <p className="mt-0.5 text-muted-foreground">{body}</p>
          {update.changes &&
            (update.changes.features.length > 0 || update.changes.fixes.length > 0) && (
              <WhatsNew changes={update.changes} />
            )}
          {updating && (
            <p className="mt-1.5 flex items-center gap-1.5 font-medium" data-testid="host-updating">
              <Loader2Icon className="size-3.5 animate-spin" aria-hidden="true" />
              Updating {host.name}…
            </p>
          )}
          {progress?.state === "finished" && (
            <p className="mt-1.5 font-medium">{host.name} did not update.</p>
          )}
          {progress?.state === "failed" && (
            <p className="mt-1.5 font-medium text-destructive">
              Updating {host.name} failed
              {progress.exit_code !== null ? ` (exit status ${progress.exit_code})` : ""}.
            </p>
          )}
          {progress && !updating && progress.message && (
            <pre className="mt-1 max-h-40 overflow-auto whitespace-pre-wrap rounded bg-background/60 px-2 py-1 font-mono text-xs">
              {progress.message}
            </pre>
          )}
          {updateError && (
            <p role="alert" className="mt-1.5 text-destructive">
              {updateError}
            </p>
          )}
          {!updating && shownCommand && (
            <div className="mt-1.5 flex flex-wrap gap-2">
              <CommandCopyButton command={shownCommand} />
            </div>
          )}
          <div className="mt-1.5 flex flex-wrap gap-x-3 gap-y-1">
            {canUpdate && !updating && (
              <button
                type="button"
                className="font-medium underline underline-offset-2 hover:no-underline"
                disabled={updatePending}
                onClick={() => {
                  setManualCommandHost(null);
                  onUpdate?.();
                }}
              >
                {progress ? "Try again" : "Update now"}
              </button>
            )}
            {!updating && (
              <button
                type="button"
                className="underline underline-offset-2 hover:no-underline"
                onClick={onDismiss}
              >
                Not now
              </button>
            )}
            {canUpdate && didNotUpdate && update.command && !showManualCommand && (
              <button
                type="button"
                className="underline underline-offset-2 hover:no-underline"
                onClick={() => setManualCommandHost(host.host_id)}
              >
                Or run it by hand
              </button>
            )}
          </div>
          {canUpdate && !updating && (
            <p className="mt-1.5 text-muted-foreground" data-testid="host-update-keeps-runners">
              {update.keeps_runners
                ? "Running sessions keep going through the restart."
                : "Restarting stops running sessions mid-turn; they resume on your next message."}
            </p>
          )}
        </div>
      </div>
    </div>
  );
}
