/**
 * `/create-passkey`: create a passkey for a mobile app that opened this browser tab.
 *
 * The app's WebView can't always create one, so its settings page starts the enrolment and opens
 * this page in a system browser tab, which has no session. It creates the passkey and follows the
 * app's `omnigent://` link with it; the app's page saves it (see passkeyTab.ts).
 */

import { useState } from "react";
import { Button } from "@/components/ui/button";
import { useAppName } from "@/lib/branding";
import { passkeyTabLink, readPasskeyTabRequest } from "@/lib/passkeyTab";
import { createPasskeyCredential, passkeyRecoveryHint } from "@/lib/webauthn";
import { AuthCardShell } from "@/pages/onboarding/AuthCardShell";

export function CreatePasskeyPage() {
  const appName = useAppName();
  const [request] = useState(() => readPasskeyTabRequest(window.location.hash));
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // The app's link carrying the new passkey's public half.
  const [appLink, setAppLink] = useState<string | null>(null);

  // A button press: browsers may refuse a passkey the page asks for by itself, and a link someone
  // else crafted then does nothing until the user agrees.
  const create = async () => {
    if (!request) return;
    setBusy(true);
    setError(null);
    try {
      const link = passkeyTabLink(request.state, await createPasskeyCredential(request.options));
      setAppLink(link);
      window.location.href = link;
    } catch (err) {
      const message = err instanceof Error ? err.message : "Could not create the passkey";
      setError(passkeyRecoveryHint("create", err) ?? message);
    } finally {
      setBusy(false);
    }
  };

  if (appLink) {
    return (
      <AuthCardShell>
        <div className="space-y-4 text-center">
          <h1 className="text-2xl font-semibold tracking-tight">Passkey created</h1>
          <p className="text-ui text-muted-foreground">
            Return to the {appName} app to finish adding it. If it didn't open by itself, open it
            here within a minute.
          </p>
          {/* Browsers may block an app link the page follows by itself; a tap always works. */}
          <Button asChild className="w-full">
            <a href={appLink}>Open the app</a>
          </Button>
        </div>
      </AuthCardShell>
    );
  }

  const problem = request ? error : "This link is incomplete.";
  return (
    <AuthCardShell>
      <div className="flex flex-col gap-4">
        <div className="space-y-1 text-center">
          <h1 className="text-2xl font-semibold tracking-tight">Create your passkey</h1>
          {request && (
            <p className="text-ui text-muted-foreground">
              Only go on if you are adding a passkey in the {appName} app.
            </p>
          )}
        </div>
        {request && (
          <dl className="flex flex-col gap-0.5 rounded-md border border-border bg-muted/40 px-3 py-2">
            <dt className="text-xs text-muted-foreground">Account</dt>
            <dd className="break-words text-sm text-foreground">{request.options.user.name}</dd>
          </dl>
        )}
        {problem && (
          <div
            role="alert"
            className="rounded-md border border-destructive/40 bg-destructive/10 px-3 py-2 text-ui text-destructive"
          >
            <p>{problem}</p>
            <p>If you can't go on here, start again from the app.</p>
          </div>
        )}
        {request && (
          <Button
            type="button"
            className="w-full"
            disabled={busy}
            onClick={() => void create()}
            componentId="create_passkey.create"
          >
            {busy ? "Creating…" : "Create passkey"}
          </Button>
        )}
      </div>
    </AuthCardShell>
  );
}
