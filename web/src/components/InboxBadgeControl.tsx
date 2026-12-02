import { useQueryClient } from "@tanstack/react-query";
import { useCallback, useEffect, useRef, useState } from "react";
import { toast } from "sonner";

import { Button } from "@/components/ui/button";
import { RadioGroup, RadioGroupItem } from "@/components/ui/radio-group";
import { useInboxBadgeQueryKey } from "@/hooks/useInboxBadgeMode";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import type { InboxBadgeMode } from "@/lib/capabilities";
import { getInboxBadge, saveInboxBadge } from "@/lib/inboxBadgeApi";
import { SettingsEntryLabel, SettingsItem } from "@/pages/settings/search/SettingsItem";
import { INBOX_BADGE_ENTRY } from "@/pages/settings/search/catalog/general";
import { settingsControlProps } from "@/pages/settings/search/settingsControl";

type LoadState = "loading" | "ready" | "error";

const CHOICES: readonly { value: InboxBadgeMode; label: string }[] = [
  { value: "approvals_only", label: "Questions & approvals" },
  { value: "all", label: "All unread" },
];

/** Picks what the signed-in user's sidebar Inbox badge counts; the server stores the choice. */
export function InboxBadgeControl() {
  const info = useServerInfo();
  const queryClient = useQueryClient();
  const queryKey = useInboxBadgeQueryKey();
  const [loadState, setLoadState] = useState<LoadState>("loading");
  const [effective, setEffective] = useState<InboxBadgeMode>("all");
  const [serverDefault, setServerDefault] = useState<InboxBadgeMode>("all");
  const [saving, setSaving] = useState(false);
  const mountedRef = useRef(false);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const load = useCallback(async () => {
    setLoadState("loading");
    try {
      const current = await getInboxBadge();
      if (!mountedRef.current) return;
      setEffective(current.effective);
      setServerDefault(current.default);
      setLoadState("ready");
    } catch {
      if (mountedRef.current) setLoadState("error");
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const choose = useCallback(
    async (next: InboxBadgeMode) => {
      setSaving(true);
      try {
        const result = await saveInboxBadge(next);
        if (mountedRef.current) setEffective(result.effective);
        // The sidebar badge reads the same query.
        await queryClient.invalidateQueries({ queryKey });
      } catch (error) {
        const reason = error instanceof Error ? error.message : String(error);
        toast.error(`Couldn't save the Inbox badge setting: ${reason}`);
      } finally {
        if (mountedRef.current) setSaving(false);
      }
    },
    [queryClient, queryKey],
  );

  const defaultMode =
    serverDefault ?? (info !== "loading" ? info.inbox_badge_default : undefined) ?? "all";
  const defaultLabel = CHOICES.find((choice) => choice.value === defaultMode)?.label;

  return (
    <SettingsItem
      entry={INBOX_BADGE_ENTRY}
      className="flex flex-col gap-3"
      data-testid="inbox-badge-control"
    >
      <SettingsEntryLabel
        entry={INBOX_BADGE_ENTRY}
        description={
          <>
            <p>{INBOX_BADGE_ENTRY.description}</p>
            {loadState === "ready" && (
              <p data-testid="inbox-badge-default">This server's default is "{defaultLabel}".</p>
            )}
          </>
        }
      />
      <RadioGroup
        {...settingsControlProps(INBOX_BADGE_ENTRY)}
        value={effective}
        disabled={loadState !== "ready" || saving}
        onValueChange={(next) => void choose(next as InboxBadgeMode)}
        data-testid="inbox-badge-choices"
      >
        {CHOICES.map((choice) => (
          <label key={choice.value} className="flex items-center gap-2 text-sm">
            <RadioGroupItem
              value={choice.value}
              aria-label={choice.label}
              data-testid={`inbox-badge-${choice.value}`}
            />
            {choice.label}
          </label>
        ))}
      </RadioGroup>
      {loadState === "error" && (
        <div className="flex items-center justify-between gap-3">
          <span className="text-sm text-muted-foreground" data-testid="inbox-badge-status">
            Couldn't load your Inbox badge setting.
          </span>
          <Button
            variant="outline"
            size="sm"
            onClick={() => void load()}
            {...settingsControlProps(INBOX_BADGE_ENTRY, "retry")}
            data-testid="inbox-badge-retry"
            componentId="settings.general.inbox_badge.retry"
          >
            Retry
          </Button>
        </div>
      )}
    </SettingsItem>
  );
}
