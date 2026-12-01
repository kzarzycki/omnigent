import { useReducer } from "react";
import { ArrowUpCircleIcon } from "lucide-react";
import { useHosts, type Host, type HostUpdate, type HostUpdateChanges } from "@/hooks/useHosts";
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

/** The session's host and the update it needs, while it runs a build the server doesn't want. */
export function useOutdatedHost(hostId: string | null | undefined) {
  const { data: hosts } = useHosts({ enabled: Boolean(hostId) });
  const [, refresh] = useReducer((value: number) => value + 1, 0);
  const host = hosts?.find((candidate) => candidate.host_id === hostId);
  const update = host?.status === "online" ? host.update : null;
  return {
    outdated: host && update && !isDismissed(host, update) ? { host, update } : null,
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

function bannerCopy(host: Host, update: HostUpdate): { title: string; body: string } {
  const how = update.command
    ? `Run this on ${host.name} to update it.`
    : `Update ${host.name} to continue.`;
  if (update.required) {
    return {
      title: `${host.name} must update to start new sessions.`,
      body: `It runs ${update.current}; this server requires ${update.minimum} or newer. ${how} Running sessions are not affected.`,
    };
  }
  if (update.minimum && update.required_from) {
    return {
      title: `${host.name} must update by ${requiredFromLabel(update.required_from)}.`,
      body: `It runs ${update.current}; from that date new sessions need ${update.minimum} or newer. ${how} Running sessions will keep running.`,
    };
  }
  return {
    title: `Omnigent ${update.target} is available for ${host.name}.`,
    body: `It runs ${update.current}. ${
      update.command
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
  hasPinnedAbove = false,
}: {
  outdated: OutdatedHost;
  onDismiss: () => void;
  hasPinnedAbove?: boolean;
}) {
  const { title, body } = bannerCopy(host, update);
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
          {update.command && (
            <div className="mt-1.5 flex flex-wrap gap-2">
              <CommandCopyButton command={update.command} />
            </div>
          )}
          <div className="mt-1.5 flex flex-wrap gap-x-3 gap-y-1">
            <button
              type="button"
              className="underline underline-offset-2 hover:no-underline"
              onClick={onDismiss}
            >
              Not now
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}
