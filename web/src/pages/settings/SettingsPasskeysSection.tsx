import { useCallback, useEffect, useState } from "react";
import { KeyRoundIcon, LogInIcon, PlusIcon, Trash2Icon } from "lucide-react";
import { SettingsGroup } from "@/components/SettingsGroup";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import {
  beginPasskeyEnrolment,
  deletePasskey,
  finishPasskeyEnrolment,
  listPasskeys,
  type EnrolledPasskey,
} from "@/lib/approvalsApi";
import {
  forgetReturnedReauth,
  goToSignIn,
  proveWithPasskey,
  proveWithPassword,
  proveWithSignIn,
  returnedReauth,
  startSignIn,
} from "@/lib/reauth";
import { canOpenBrowserTab } from "@/lib/nativeBridge";
import { createPasskeyInTab, proveInTab } from "@/lib/passkeyTab";
import { Link } from "@/lib/routing";
import {
  createPasskeyCredential,
  isWebAuthnSupported,
  passkeyRecoveryHint,
  PasskeyStepError,
  type PasskeyStep,
} from "@/lib/webauthn";

const ENROL = { purpose: "passkey_enrol" } as const;

async function runStep<T>(step: PasskeyStep, fn: () => Promise<T>): Promise<T> {
  try {
    return await fn();
  } catch (err) {
    throw new PasskeyStepError(step, err);
  }
}

function formatDate(epochSeconds: number | null): string {
  if (epochSeconds === null) return "Never";
  return new Date(epochSeconds * 1000).toLocaleString();
}

export function SettingsPasskeysSection() {
  const [passkeys, setPasskeys] = useState<EnrolledPasskey[]>([]);
  const [firstMethod, setFirstMethod] = useState<"password" | "enrolment_code">("password");
  const [passwordStepUp, setPasswordStepUp] = useState(false);
  const [addMethod, setAddMethod] = useState<"password" | "passkey" | "oidc">("password");
  const [oidcStepUp, setOidcStepUp] = useState(false);
  const [firstViaOidc, setFirstViaOidc] = useState(true);
  // Back from an SSO re-authentication: the challenge it answered, and the label chosen.
  const [resumed, setResumed] = useState<{ challengeId: string; name: string } | null>(() => {
    const returned = returnedReauth();
    if (returned?.pending.purpose !== "passkey_enrol") return null;
    return { challengeId: returned.challengeId, name: returned.pending.name ?? "Passkey" };
  });
  const [loading, setLoading] = useState(true);
  const [name, setName] = useState("");
  const [password, setPassword] = useState("");
  const [enrolmentCode, setEnrolmentCode] = useState("");
  const [enrolling, setEnrolling] = useState(false);
  const [deletingId, setDeletingId] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  // In the Android app the browser runs the passkey, since its WebView may refuse to.
  const inTab = canOpenBrowserTab();

  const refresh = useCallback(async () => {
    setError(null);
    try {
      const resp = await listPasskeys();
      setPasskeys(resp.data);
      setFirstMethod(resp.first_enrolment_method);
      const passwordAllowed = resp.additional_password_allowed ?? false;
      setPasswordStepUp(passwordAllowed);
      setOidcStepUp(resp.oidc_step_up_allowed ?? false);
      if (!passwordAllowed && resp.oidc_step_up_allowed) setAddMethod("oidc");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load passkeys");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  useEffect(() => {
    if (resumed) forgetReturnedReauth(resumed.challengeId);
  }, [resumed]);

  const reportEnrolError = (err: unknown) => {
    if (err instanceof PasskeyStepError) {
      const hint = passkeyRecoveryHint(err.step, err.cause);
      setError(hint ? `${err.message}. ${hint}` : err.message);
    } else {
      setError(err instanceof Error ? err.message : "Passkey enrolment failed");
    }
  };

  const registerAndFinish = async (
    beginResp: Awaited<ReturnType<typeof beginPasskeyEnrolment>>,
    label: string,
  ) => {
    const regCredential = await runStep("create", () =>
      inTab ? createPasskeyInTab(beginResp.options) : createPasskeyCredential(beginResp.options),
    );
    const finished = await runStep("finish", () =>
      finishPasskeyEnrolment({
        challenge_id: beginResp.challenge_id,
        name: label,
        credential: regCredential,
      }),
    );
    setPasskeys((prev) => [...prev, finished.passkey]);
    setName("");
    setPassword("");
    setEnrolmentCode("");
    setNotice(`Enrolled passkey "${finished.passkey.name}".`);
  };

  // A button press, so the browser lets the page create the passkey.
  const handleFinishAfterSignIn = async () => {
    if (!resumed) return;
    setEnrolling(true);
    setError(null);
    setNotice(null);
    try {
      const beginResp = await runStep("begin", async () =>
        beginPasskeyEnrolment({
          name: resumed.name,
          reauth_proof: await proveWithSignIn(resumed.challengeId),
        }),
      );
      await registerAndFinish(beginResp, resumed.name);
    } catch (err) {
      reportEnrolError(err);
    } finally {
      setResumed(null);
      setEnrolling(false);
    }
  };

  const handleEnrol = async (e: React.FormEvent) => {
    e.preventDefault();
    setEnrolling(true);
    setError(null);
    setNotice(null);
    const label = name.trim() || "Passkey";
    try {
      const viaOidc =
        oidcStepUp &&
        (passkeys.length === 0
          ? firstMethod === "enrolment_code" && firstViaOidc
          : effectiveAddMethod === "oidc");
      if (viaOidc && !inTab) {
        goToSignIn(await runStep("begin", () => startSignIn({ ...ENROL, name: label })));
        return;
      }
      let approvedBy: { reauth_proof: string } | { enrolment_code: string };
      if (viaOidc) {
        approvedBy = { reauth_proof: await runStep("proof", () => proveInTab(ENROL)) };
      } else if (passkeys.length === 0 && firstMethod === "enrolment_code") {
        approvedBy = { enrolment_code: enrolmentCode.trim() };
      } else if (passkeys.length === 0 || effectiveAddMethod === "password") {
        approvedBy = {
          reauth_proof: await runStep("begin", () => proveWithPassword(ENROL, password)),
        };
      } else {
        approvedBy = {
          reauth_proof: await runStep("proof", () =>
            inTab ? proveInTab(ENROL) : proveWithPasskey(ENROL),
          ),
        };
      }
      const beginResp = await runStep("begin", () =>
        beginPasskeyEnrolment({ name: label, ...approvedBy }),
      );
      await registerAndFinish(beginResp, label);
    } catch (err) {
      reportEnrolError(err);
    } finally {
      setEnrolling(false);
    }
  };

  const handleDelete = async (passkeyId: string) => {
    setDeletingId(passkeyId);
    setError(null);
    setNotice(null);
    try {
      await deletePasskey(passkeyId);
      setPasskeys((prev) => prev.filter((pk) => pk.id !== passkeyId));
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to remove passkey");
    } finally {
      setDeletingId(null);
    }
  };

  const webauthnSupported = inTab || isWebAuthnSupported();
  const isFirst = passkeys.length === 0;
  const addOptions = [
    ...(passwordStepUp ? (["password"] as const) : []),
    ...(oidcStepUp ? (["oidc"] as const) : []),
    "passkey" as const,
  ];
  const effectiveAddMethod = addOptions.includes(addMethod) ? addMethod : addOptions[0];
  const ADD_METHOD_LABELS = {
    password: "Account password", // pragma: allowlist secret
    oidc: "Sign in again",
    passkey: "Existing passkey",
  } as const;
  return (
    <div className="flex flex-col gap-6 py-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h1 className="text-lg font-semibold text-foreground">Passkeys</h1>
          <p className="text-sm text-muted-foreground">
            Passkeys are the fastest way to confirm approval broker requests from your phone,
            laptop, or security key, so agents cannot approve their own cards.
          </p>
        </div>
        <Button asChild size="sm" variant="outline">
          <Link to="/grants" componentId="settings.passkeys.view_grants">
            View live grants
          </Link>
        </Button>
      </div>

      {!webauthnSupported && (
        <p
          role="alert"
          className="rounded-md border border-destructive/40 bg-destructive/10 px-3 py-2 text-sm text-destructive"
        >
          This browser or origin does not support WebAuthn passkeys. Open Omnigent over HTTPS (or
          localhost) to enrol a passkey.
        </p>
      )}

      {error && (
        <p
          role="alert"
          className="rounded-md border border-destructive/40 bg-destructive/10 px-3 py-2 text-sm text-destructive"
        >
          {error}
        </p>
      )}

      {notice && (
        <p className="rounded-md border border-border bg-muted/40 px-3 py-2 text-sm text-foreground">
          {notice}
        </p>
      )}

      {resumed && (
        <div className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-border bg-muted/40 px-3 py-2 text-sm text-foreground">
          <span>Signed in again. Finish adding passkey "{resumed.name}" on this device.</span>
          <Button
            type="button"
            size="sm"
            disabled={enrolling || !webauthnSupported}
            onClick={() => void handleFinishAfterSignIn()}
            componentId="settings.passkeys.finish_after_sign_in"
          >
            <PlusIcon className="mr-1.5 size-3.5" />
            {enrolling ? "Enrolling…" : "Finish adding passkey"}
          </Button>
        </div>
      )}

      <SettingsGroup title="Enrolled passkeys">
        {loading ? (
          <p className="px-4 py-3 text-sm text-muted-foreground">Loading passkeys…</p>
        ) : passkeys.length === 0 ? (
          <p className="px-4 py-3 text-sm text-muted-foreground">
            No passkeys enrolled yet. Until you add one, approvals need a fresh sign-in or your
            password where this server offers them; a passkey makes them a single tap.
          </p>
        ) : (
          <div className="flex flex-col divide-y divide-border">
            {passkeys.map((pk) => (
              <div
                key={pk.id}
                data-testid={`passkey-row-${pk.id}`}
                className="flex flex-wrap items-center justify-between gap-3 px-4 py-3"
              >
                <div className="flex items-center gap-2.5">
                  <KeyRoundIcon className="size-4 text-muted-foreground" />
                  <div className="flex flex-col">
                    <span className="text-sm font-medium text-foreground">{pk.name}</span>
                    <span className="text-xs text-muted-foreground">
                      Added {formatDate(pk.created_at)} · Last used {formatDate(pk.last_used_at)}
                    </span>
                  </div>
                </div>
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  disabled={deletingId === pk.id}
                  onClick={() => void handleDelete(pk.id)}
                  componentId={`settings.passkeys.delete.${pk.id}`}
                >
                  <Trash2Icon className="mr-1.5 size-3.5" />
                  {deletingId === pk.id ? "Removing…" : "Remove"}
                </Button>
              </div>
            ))}
          </div>
        )}
      </SettingsGroup>

      <SettingsGroup title={isFirst ? "Enrol your first passkey" : "Add another passkey"}>
        <form onSubmit={(e) => void handleEnrol(e)} className="flex flex-col gap-3 px-4 py-3">
          <div className="flex flex-col gap-1">
            <label htmlFor="passkey-name" className="text-xs font-medium text-foreground">
              Passkey label
            </label>
            <Input
              id="passkey-name"
              placeholder="e.g. iPhone, MacBook Touch ID, YubiKey"
              value={name}
              onChange={(e) => setName(e.target.value)}
              disabled={enrolling}
            />
          </div>

          {isFirst ? (
            firstMethod === "password" ? (
              <div className="flex flex-col gap-1">
                <label htmlFor="passkey-password" className="text-xs font-medium text-foreground">
                  Account password (required for first passkey)
                </label>
                <Input
                  id="passkey-password"
                  type="password"
                  autoComplete="current-password"
                  value={password}
                  onChange={(e) => setPassword(e.target.value)}
                  disabled={enrolling}
                  required
                />
              </div>
            ) : oidcStepUp && firstViaOidc ? (
              <div className="flex flex-col gap-1">
                <p className="text-xs text-muted-foreground">
                  You will sign in again with your identity provider to confirm it is you, then come
                  back here to create the passkey.
                </p>
                <button
                  type="button"
                  className="self-start text-xs text-muted-foreground underline-offset-2 hover:underline"
                  onClick={() => setFirstViaOidc(false)}
                >
                  Use a one-time enrolment code instead
                </button>
              </div>
            ) : (
              <div className="flex flex-col gap-1">
                <label htmlFor="passkey-code" className="text-xs font-medium text-foreground">
                  One-time enrolment code
                </label>
                <p className="text-xs text-muted-foreground">
                  Generate a code on the server machine with{" "}
                  <code className="rounded bg-muted px-1 font-mono">
                    omnigent passkeys enroll-code
                  </code>
                  .
                </p>
                <Input
                  id="passkey-code"
                  placeholder="Paste one-time enrolment code"
                  value={enrolmentCode}
                  onChange={(e) => setEnrolmentCode(e.target.value)}
                  disabled={enrolling}
                  required
                />
              </div>
            )
          ) : (
            <div className="flex flex-col gap-2">
              {addOptions.length > 1 && (
                <div role="radiogroup" aria-label="Verify with" className="flex flex-wrap gap-2">
                  {addOptions.map((m) => (
                    <Button
                      key={m}
                      type="button"
                      size="sm"
                      role="radio"
                      aria-checked={effectiveAddMethod === m}
                      variant={effectiveAddMethod === m ? "default" : "outline"}
                      disabled={enrolling}
                      onClick={() => setAddMethod(m)}
                      componentId={`settings.passkeys.verify_with.${m}`}
                    >
                      {ADD_METHOD_LABELS[m]}
                    </Button>
                  ))}
                </div>
              )}
              {effectiveAddMethod === "oidc" ? (
                <p className="text-xs text-muted-foreground">
                  <LogInIcon className="mr-1 inline size-3.5" />
                  Sign in again with your identity provider, then come back here to create the
                  passkey. Use this on a device that does not have your existing passkey.
                </p>
              ) : effectiveAddMethod === "password" ? (
                <div className="flex flex-col gap-1">
                  <label htmlFor="passkey-password" className="text-xs font-medium text-foreground">
                    Account password
                  </label>
                  <p className="text-xs text-muted-foreground">
                    Use this on a device that does not have your existing passkey.
                  </p>
                  <Input
                    id="passkey-password"
                    type="password"
                    autoComplete="current-password"
                    value={password}
                    onChange={(e) => setPassword(e.target.value)}
                    disabled={enrolling}
                    required
                  />
                </div>
              ) : (
                <p className="text-xs text-muted-foreground">
                  Step 1: Verify with an existing passkey. Adding another passkey will first prompt
                  one of your existing passkeys to confirm.
                </p>
              )}
            </div>
          )}

          <div>
            <Button
              type="submit"
              size="sm"
              disabled={enrolling || !webauthnSupported}
              componentId="settings.passkeys.enrol"
            >
              <PlusIcon className="mr-1.5 size-3.5" />
              {enrolling ? "Enrolling…" : "Enrol passkey"}
            </Button>
          </div>
        </form>
      </SettingsGroup>
    </div>
  );
}
