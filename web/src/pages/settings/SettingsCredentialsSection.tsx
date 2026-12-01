import { useRef, useState } from "react";
import { toast } from "sonner";
import { Loader2Icon } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { SettingsGroup } from "@/components/SettingsGroup";
import {
  API_KEY_CREDENTIAL_KINDS,
  SUBSCRIPTION_CREDENTIAL_KINDS,
  buildCredentialPayload,
  isApiKeyKind,
  useHarnessCredentials,
  useRevokeCredential,
  useSaveCredential,
  type CredentialKind,
  type CredentialStatus,
} from "@/hooks/useHarnessCredentials";

const KIND_LABELS: Record<CredentialKind, { name: string; hint: string }> = {
  claude: {
    name: "Claude",
    hint: "Contents of ~/.claude/.credentials.json (on macOS that file holds no tokens: see below), or the long-lived token printed by `claude setup-token`",
  },
  codex: { name: "Codex", hint: "Contents of ~/.codex/auth.json" },
  antigravity: {
    name: "Antigravity",
    hint: "Contents of ~/.gemini/antigravity-cli/antigravity-oauth-token",
  },
  anthropic: { name: "Anthropic API key", hint: "An Anthropic API key" },
  openai: { name: "OpenAI API key", hint: "An OpenAI API key" },
  gemini: { name: "Gemini API key", hint: "A Gemini API key" },
};

function formatExpiry(epochSeconds: number | null | undefined): string | null {
  if (typeof epochSeconds !== "number") return null;
  const when = new Date(epochSeconds * 1000);
  const label = when.toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
  return epochSeconds * 1000 < Date.now() ? `expired ${label}` : `expires ${label}`;
}

function CredentialRow({
  kind,
  status,
  onEnroll,
  onRevoke,
}: {
  kind: CredentialKind;
  status: CredentialStatus | undefined;
  onEnroll: (kind: CredentialKind) => void;
  onRevoke: (kind: CredentialKind) => void;
}) {
  const connected = status?.connected === true;
  const detail = connected
    ? [
        status.auth_kind === "setup_token"
          ? "setup token"
          : (status.account_label ?? status.key_hint),
        status.needs_reauth ? "needs re-enrollment" : formatExpiry(status.access_expires_at),
      ]
        .filter(Boolean)
        .join(" · ")
    : "";
  return (
    <li
      className="flex items-center justify-between gap-3 py-3 first:pt-0 last:pb-0"
      data-testid={`credential-row-${kind}`}
    >
      <div className="min-w-0">
        <div className="text-sm font-medium">{KIND_LABELS[kind].name}</div>
        <div className="truncate text-xs text-muted-foreground">
          {connected ? `Enrolled${detail ? ` · ${detail}` : ""}` : "Not enrolled"}
        </div>
      </div>
      <div className="flex shrink-0 gap-2">
        <Button size="sm" variant="outline" onClick={() => onEnroll(kind)}>
          {connected ? "Replace" : "Enroll"}
        </Button>
        {connected && (
          <Button
            size="sm"
            variant="outline"
            aria-label={`Revoke ${KIND_LABELS[kind].name}`}
            onClick={() => onRevoke(kind)}
          >
            Revoke
          </Button>
        )}
      </div>
    </li>
  );
}

function EnrollDialog({ kind, onClose }: { kind: CredentialKind | null; onClose: () => void }) {
  const save = useSaveCredential();
  const [text, setText] = useState("");
  const [baseUrl, setBaseUrl] = useState("");
  const [error, setError] = useState<string | null>(null);
  const fileRef = useRef<HTMLInputElement>(null);

  const close = () => {
    setText("");
    setBaseUrl("");
    setError(null);
    save.reset();
    onClose();
  };

  const submit = async () => {
    if (kind === null) return;
    let payload: Record<string, unknown>;
    try {
      payload = buildCredentialPayload(kind, text, baseUrl);
    } catch (e) {
      setError((e as Error).message);
      return;
    }
    try {
      await save.mutateAsync({ kind, payload });
    } catch (e) {
      setError((e as Error).message || "Could not save the credential.");
      return;
    }
    toast.success(`${KIND_LABELS[kind].name} enrolled`);
    close();
  };

  return (
    <Dialog open={kind !== null} onOpenChange={(open) => !open && close()}>
      <DialogContent className="max-h-[85vh] overflow-y-auto">
        {kind !== null && (
          <>
            <DialogHeader>
              <DialogTitle>Enroll {KIND_LABELS[kind].name}</DialogTitle>
              <DialogDescription>
                {KIND_LABELS[kind].hint}. It is encrypted on the server and never shown again.
              </DialogDescription>
              {kind === "claude" && (
                <p className="text-xs text-muted-foreground">
                  On macOS, Claude Code stores credentials in Keychain. Easiest: run{" "}
                  <code className="break-all rounded bg-muted px-1 py-0.5 font-mono text-[11px]">
                    omnigent credentials push claude
                  </code>
                  , which reads it for you. Or run{" "}
                  <code className="break-all rounded bg-muted px-1 py-0.5 font-mono text-[11px]">
                    security find-generic-password -s &quot;Claude Code-credentials&quot; -a
                    &quot;$USER&quot; -w
                  </code>{" "}
                  and paste the output.
                </p>
              )}
            </DialogHeader>
            {isApiKeyKind(kind) ? (
              <div className="flex flex-col gap-3">
                <Input
                  type="password"
                  autoComplete="off"
                  aria-label="API key"
                  placeholder="API key"
                  value={text}
                  onChange={(e) => setText(e.target.value)}
                />
                <Input
                  aria-label="Base URL (optional)"
                  placeholder="Base URL (optional)"
                  value={baseUrl}
                  onChange={(e) => setBaseUrl(e.target.value)}
                />
              </div>
            ) : (
              <div className="flex flex-col gap-3">
                <Textarea
                  aria-label="Credential JSON"
                  placeholder={
                    kind === "claude"
                      ? "Paste the JSON login file, or the sk-ant-oat01-… token from `claude setup-token`"
                      : "Paste the JSON login file"
                  }
                  autoComplete="off"
                  spellCheck={false}
                  rows={6}
                  className="field-sizing-fixed min-h-32 max-h-48 resize-y overflow-y-auto font-mono text-xs"
                  value={text}
                  onChange={(e) => setText(e.target.value)}
                />
                <input
                  ref={fileRef}
                  type="file"
                  className="hidden"
                  aria-label="Choose credential file"
                  onChange={async (e) => {
                    const f = e.target.files?.[0];
                    if (f) setText(await f.text());
                    e.target.value = "";
                  }}
                />
                <Button variant="outline" size="sm" onClick={() => fileRef.current?.click()}>
                  Choose file…
                </Button>
                <p className="text-xs text-muted-foreground">
                  On macOS, press{" "}
                  <kbd className="rounded border px-1 font-mono text-[11px]">Cmd+Shift+.</kbd> in
                  the file picker to show hidden dot-folders (<code>~/.claude</code>,{" "}
                  <code>~/.codex</code>, <code>~/.gemini</code>).
                </p>
              </div>
            )}
            {error && (
              <p role="alert" className="text-sm text-destructive">
                {error}
              </p>
            )}
            <DialogFooter>
              <Button variant="outline" onClick={close}>
                Cancel
              </Button>
              <Button onClick={submit} disabled={save.isPending}>
                {save.isPending && <Loader2Icon className="size-4 animate-spin" />}
                Save
              </Button>
            </DialogFooter>
          </>
        )}
      </DialogContent>
    </Dialog>
  );
}

export function SettingsCredentialsSection() {
  const query = useHarnessCredentials();
  const revoke = useRevokeCredential();
  const [enrolling, setEnrolling] = useState<CredentialKind | null>(null);
  const [revoking, setRevoking] = useState<CredentialKind | null>(null);

  const confirmRevoke = async () => {
    if (revoking === null) return;
    const kind = revoking;
    try {
      await revoke.mutateAsync(kind);
      toast.success(`${KIND_LABELS[kind].name} revoked`);
    } catch (e) {
      toast.error((e as Error).message || "Could not revoke the credential.");
    }
    setRevoking(null);
  };

  return (
    <section>
      <h1 className="settings-page-title text-2xl font-medium">Credentials</h1>
      <p className="mt-1 text-sm text-muted-foreground max-md:hidden">
        Enroll your coding-harness logins once so new hosts start signed in. Credentials are
        encrypted on the server; revoking removes them from your hosts on their next sync.
      </p>
      <div className="mt-6 flex flex-col gap-6">
        {query.isLoading ? (
          <p className="text-sm text-muted-foreground">Loading credentials…</p>
        ) : query.isError ? (
          <p role="alert" className="text-sm text-destructive">
            Could not load credentials: {(query.error as Error).message}
          </p>
        ) : query.data === null || query.data === undefined ? (
          <p className="text-sm text-muted-foreground">
            Credential storage is not enabled on this server. An operator can enable it with
            OMNIGENT_CREDENTIAL_CIPHER (see docs/HARNESS_CREDENTIALS.md).
          </p>
        ) : (
          <>
            <SettingsGroup title="Subscription logins">
              <ul className="divide-y divide-border">
                {SUBSCRIPTION_CREDENTIAL_KINDS.map((kind) => (
                  <CredentialRow
                    key={kind}
                    kind={kind}
                    status={query.data?.harnesses[kind]}
                    onEnroll={setEnrolling}
                    onRevoke={setRevoking}
                  />
                ))}
              </ul>
            </SettingsGroup>
            <SettingsGroup title="API keys">
              <ul className="divide-y divide-border">
                {API_KEY_CREDENTIAL_KINDS.map((kind) => (
                  <CredentialRow
                    key={kind}
                    kind={kind}
                    status={query.data?.api_keys[kind]}
                    onEnroll={setEnrolling}
                    onRevoke={setRevoking}
                  />
                ))}
              </ul>
            </SettingsGroup>
          </>
        )}
      </div>
      <EnrollDialog kind={enrolling} onClose={() => setEnrolling(null)} />
      <Dialog open={revoking !== null} onOpenChange={(open) => !open && setRevoking(null)}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>Revoke {revoking ? KIND_LABELS[revoking].name : ""}?</DialogTitle>
            <DialogDescription>
              The stored credential is deleted now and removed from your hosts on their next sync.
            </DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button variant="outline" onClick={() => setRevoking(null)}>
              Cancel
            </Button>
            <Button variant="destructive" onClick={confirmRevoke} disabled={revoke.isPending}>
              Revoke
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </section>
  );
}
