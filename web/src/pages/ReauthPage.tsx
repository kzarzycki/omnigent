/**
 * `/auth/reauth?challenge=<id>`: re-authenticate for a mobile app that opened this browser tab.
 *
 * The app's WebView can't always run a passkey or an SSO sign-in, so it starts the
 * re-authentication and opens this page in a system browser tab, which has no session of its own.
 * The page says what is being confirmed, and once the user has proven it's them, follows the
 * app's `omnigent://` link with a one-time code only that app can redeem. An SSO sign-in leaves
 * from here and comes back here. On the web, the page that needs a proof asks for it in place
 * (see reauth.ts).
 */

import { useEffect, useRef, useState, type ReactNode } from "react";
import {
  ACTION_KIND_LABELS,
  DURATION_LABELS,
  SCOPE_LABELS,
} from "@/components/blocks/HardApprovalCard";
import { ReauthMethods } from "@/components/blocks/ReauthMethods";
import { Button } from "@/components/ui/button";
import { useAppName } from "@/lib/branding";
import {
  finishInTab,
  goToSignIn,
  openInTab,
  type ApprovalSummary,
  type OpenedReauth,
  type StepUpMethod,
} from "@/lib/reauth";
import { useSearchParams } from "@/lib/routing";
import { getPasskeyAssertion } from "@/lib/webauthn";
import { AuthCardShell } from "@/pages/onboarding/AuthCardShell";

function Detail({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="flex flex-col gap-0.5">
      <dt className="text-xs text-muted-foreground">{label}</dt>
      <dd className="break-words text-sm text-foreground">{children}</dd>
    </div>
  );
}

function ApprovalDetails({ action }: { action: ApprovalSummary }) {
  const isSudo = action.action_kind === "sudo";
  return (
    <>
      <Detail label={isSudo ? "Command" : "Target"}>
        <code className="break-all font-mono">{action.target}</code>
      </Detail>
      {action.cwd && (
        <Detail label="Working directory">
          <code className="break-all font-mono">{action.cwd}</code>
        </Detail>
      )}
      <Detail label="Grant">
        {ACTION_KIND_LABELS[action.action_kind] ?? action.action_kind},{" "}
        {DURATION_LABELS[action.duration]}, {SCOPE_LABELS[action.scope]}
        {action.template ? (
          <>
            , any <code className="font-mono">{action.template.label}</code> command (
            {action.template.description})
          </>
        ) : (
          action.target_pattern !== action.target && (
            <>
              , <code className="break-all font-mono">{action.target_pattern}</code>
            </>
          )
        )}
      </Detail>
      {action.risk_warnings.length > 0 && (
        <ul role="alert" className="list-disc space-y-1 pl-4 text-xs text-destructive">
          {action.risk_warnings.map((warning) => (
            <li key={`${warning.code}-${warning.path ?? ""}`}>{warning.message}</li>
          ))}
        </ul>
      )}
    </>
  );
}

export function ReauthPage() {
  const appName = useAppName();
  const [params] = useSearchParams();
  const challengeId = params.get("challenge");
  const [opened, setOpened] = useState<OpenedReauth | null>(null);
  const [busy, setBusy] = useState<StepUpMethod | null>(null);
  // The app's link carrying the one-time code, once the user proved it's them.
  const [appLink, setAppLink] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const claimed = useRef(false);

  const run = async (method: StepUpMethod, answer: () => Promise<string>) => {
    setBusy(method);
    setError(null);
    try {
      const link = await answer();
      setAppLink(link);
      window.location.href = link;
    } catch (err) {
      setError(err instanceof Error ? err.message : "Re-authentication failed");
    } finally {
      setBusy(null);
    }
  };

  useEffect(() => {
    // Once: the first claim binds the challenge to this browser.
    if (!challengeId || claimed.current) return;
    claimed.current = true;
    openInTab(challengeId)
      .then((challenge) => {
        setOpened(challenge);
        // Back from the identity provider, which already proved it.
        if (challenge.sso_verified) void run("oidc", () => finishInTab(challengeId));
      })
      .catch((err: unknown) => {
        setError(err instanceof Error ? err.message : "Could not open this request");
      });
  }, [challengeId]);

  if (appLink) {
    return (
      <AuthCardShell>
        <div className="space-y-4 text-center">
          <h1 className="text-2xl font-semibold tracking-tight">Confirmed</h1>
          <p className="text-ui text-muted-foreground">
            Return to the {appName} app. If it didn't open by itself, open it here within a minute.
          </p>
          {/* Browsers may block an app link the page follows by itself; a tap always works. */}
          <Button asChild className="w-full">
            <a href={appLink}>Open the app</a>
          </Button>
        </div>
      </AuthCardShell>
    );
  }

  const problem = challengeId ? error : "This link is incomplete.";
  return (
    <AuthCardShell>
      <div className="flex flex-col gap-4">
        <div className="space-y-1 text-center">
          <h1 className="text-2xl font-semibold tracking-tight">Confirm it's you</h1>
          {opened && (
            <p className="text-ui text-muted-foreground">
              {opened.purpose === "approval"
                ? "Only go on if you are approving this request in the app."
                : "Only go on if you are adding a passkey in the app."}
            </p>
          )}
        </div>
        {opened && (
          <dl className="flex flex-col gap-2 rounded-md border border-border bg-muted/40 px-3 py-2">
            <Detail label="Account">{opened.user_id}</Detail>
            {opened.purpose === "approval" ? (
              <ApprovalDetails action={opened.action as ApprovalSummary} />
            ) : (
              <Detail label="Action">Add a passkey to this account</Detail>
            )}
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
        {opened && challengeId && !opened.sso_verified && (
          <ReauthMethods
            methods={opened.methods}
            verb="Confirm"
            busy={busy}
            disabled={busy !== null}
            id="page"
            componentIdPrefix="reauth.confirm"
            onPasskey={() =>
              void run("passkey", async () =>
                finishInTab(challengeId, {
                  credential: await getPasskeyAssertion(opened.options!),
                }),
              )
            }
            onSignIn={() => goToSignIn(opened.login_url!)}
            onPassword={(password) =>
              void run("password", () => finishInTab(challengeId, { password }))
            }
          />
        )}
      </div>
    </AuthCardShell>
  );
}
