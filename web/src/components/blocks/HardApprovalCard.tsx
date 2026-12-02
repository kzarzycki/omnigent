import { useEffect, useRef, useState } from "react";
import {
  AlertTriangleIcon,
  KeyRoundIcon,
  LockKeyholeIcon,
  LogInIcon,
  ShieldAlertIcon,
  XIcon,
} from "lucide-react";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import {
  approveHardApproval,
  beginApprovalOidcStepUp,
  clearStepUpFromUrl,
  currentReturnPath,
  currentStepUpId,
  denyHardApproval,
  forgetPendingStepUp,
  goToSignIn,
  readPendingStepUp,
  rememberPendingStepUp,
  requestApprovalChallenge,
  type ApprovalDuration,
  type ApprovalScope,
  type PendingHardApproval,
  type StepUpMethod,
} from "@/lib/approvalsApi";
import { Link } from "@/lib/routing";
import { cn } from "@/lib/utils";
import { getPasskeyAssertion } from "@/lib/webauthn";

const DURATION_LABELS: Record<ApprovalDuration, string> = {
  once: "Once",
  "1h": "1 hour",
  until_revoked: "Until revoked",
};

const SCOPE_LABELS: Record<ApprovalScope, string> = {
  session: "This session",
  host: "This host",
  everywhere: "Everywhere",
};

const ACTION_KIND_LABELS: Record<string, string> = {
  mcp_tool: "MCP tool",
  sudo: "Sudo",
  egress: "Network egress",
};

export interface HardApprovalCardProps {
  request: PendingHardApproval;
  onResolved?: (requestId: string, outcome: "approved" | "denied") => void;
  className?: string;
}

type Busy = "passkey" | "oidc" | "password" | "denying" | null;

export function HardApprovalCard({ request, onResolved, className }: HardApprovalCardProps) {
  const durations: ApprovalDuration[] =
    request.available_durations?.length > 0
      ? request.available_durations
      : ["once", "1h", "until_revoked"];
  const scopes: ApprovalScope[] =
    request.available_scopes?.length > 0
      ? request.available_scopes
      : request.action_kind === "sudo"
        ? request.session_id
          ? ["session", "host"]
          : ["host"]
        : request.host_id
          ? ["session", "host", "everywhere"]
          : ["session", "everywhere"];

  const initialDuration: ApprovalDuration = durations.includes(request.default_duration)
    ? request.default_duration
    : durations[0];
  const initialScope: ApprovalScope = scopes.includes(request.default_scope)
    ? request.default_scope
    : scopes[0];

  const [duration, setDuration] = useState<ApprovalDuration>(initialDuration);
  const [scope, setScope] = useState<ApprovalScope>(initialScope);
  // Network cards offer this exact request or the whole host for the same method; the first
  // option (the exact request) is preselected so a wider grant is a deliberate tap.
  const targetOptions = request.target_options ?? [];
  const [targetPattern, setTargetPattern] = useState<string | undefined>(
    targetOptions[0]?.target_pattern,
  );
  const targetBody = targetPattern ? { target_pattern: targetPattern } : {};
  const [busy, setBusy] = useState<Busy>(null);
  const [error, setError] = useState<string | null>(null);
  const [resolved, setResolved] = useState<"approved" | "denied" | null>(null);
  const [showPassword, setShowPassword] = useState(false);
  const [password, setPassword] = useState("");
  const resumedStepUp = useRef(false);

  // Older servers send no methods and accept only passkeys.
  const methods: StepUpMethod[] = request.step_up_methods ?? ["passkey"];
  const hasPasskey = methods.includes("passkey");
  const hasOidc = methods.includes("oidc");
  const hasPassword = methods.includes("password");

  // Back from an SSO re-authentication started on this card: finish the approval
  // with the choices made before leaving.
  useEffect(() => {
    if (resumedStepUp.current) return;
    const stepUpId = currentStepUpId();
    if (!stepUpId) return;
    const pending = readPendingStepUp(stepUpId);
    if (pending?.purpose !== "approval" || pending.request_id !== request.id) return;
    resumedStepUp.current = true;
    forgetPendingStepUp(stepUpId);
    clearStepUpFromUrl();
    setDuration(pending.duration);
    setScope(pending.scope);
    setTargetPattern(pending.target_pattern);
    setBusy("oidc");
    setError(null);
    approveHardApproval(request.id, {
      duration: pending.duration,
      scope: pending.scope,
      ...(pending.target_pattern ? { target_pattern: pending.target_pattern } : {}),
      step_up_id: stepUpId,
    })
      .then(() => {
        setResolved("approved");
        onResolved?.(request.id, "approved");
      })
      .catch((err: unknown) => {
        setError(err instanceof Error ? err.message : "Sign-in approval failed");
      })
      .finally(() => setBusy(null));
  }, [request.id, onResolved]);

  const handleApprove = async () => {
    setBusy("passkey");
    setError(null);
    try {
      const challenge = await requestApprovalChallenge(request.id, {
        duration,
        scope,
        ...targetBody,
      });
      const credential = await getPasskeyAssertion(challenge.options);
      await approveHardApproval(request.id, {
        challenge_id: challenge.challenge_id,
        duration,
        scope,
        ...targetBody,
        credential,
      });
      setResolved("approved");
      onResolved?.(request.id, "approved");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Passkey approval failed");
    } finally {
      setBusy(null);
    }
  };

  const handleOidcApprove = async () => {
    setBusy("oidc");
    setError(null);
    try {
      const started = await beginApprovalOidcStepUp(request.id, {
        duration,
        scope,
        ...targetBody,
        return_to: currentReturnPath(),
      });
      rememberPendingStepUp(started.step_up_id, {
        purpose: "approval",
        request_id: request.id,
        duration,
        scope,
        ...targetBody,
      });
      goToSignIn(started.login_url);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not start sign-in");
      setBusy(null);
    }
  };

  const handlePasswordApprove = async (e: React.FormEvent) => {
    e.preventDefault();
    setBusy("password");
    setError(null);
    try {
      await approveHardApproval(request.id, { duration, scope, ...targetBody, password });
      setPassword("");
      setResolved("approved");
      onResolved?.(request.id, "approved");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Password approval failed");
    } finally {
      setBusy(null);
    }
  };

  const handleDeny = async () => {
    setBusy("denying");
    setError(null);
    try {
      await denyHardApproval(request.id);
      setResolved("denied");
      onResolved?.(request.id, "denied");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to deny request");
    } finally {
      setBusy(null);
    }
  };

  const actionLabel = ACTION_KIND_LABELS[request.action_kind] ?? request.action_kind;
  const isSudo = request.action_kind === "sudo";
  const execConstraints = request.exec_constraints ?? null;
  const riskWarnings = request.risk_warnings ?? [];

  return (
    <Alert data-testid="hard-approval-card" className={cn("flex flex-col gap-3", className)}>
      <AlertTitle className="flex flex-wrap items-center gap-2 text-ui">
        <ShieldAlertIcon className="size-4 text-status-yellow" />
        <span>
          {hasPasskey && methods.length === 1 ? "Passkey approval required" : "Approval required"}
        </span>
        <span className="rounded bg-muted px-1.5 py-0.5 text-xs font-normal text-muted-foreground">
          {actionLabel}
        </span>
        {request.unattributed && (
          <span
            data-testid="hard-approval-unattributed"
            className="rounded bg-destructive/15 px-1.5 py-0.5 text-xs font-medium text-destructive"
          >
            Unattributed caller
          </span>
        )}
      </AlertTitle>
      <AlertDescription className="flex flex-col gap-3 text-sm">
        {riskWarnings.length > 0 && (
          <div
            role="alert"
            data-testid="hard-approval-risk-warnings"
            className="flex flex-col gap-1.5 rounded-md border border-destructive/50 bg-destructive/10 px-3 py-2 text-xs text-destructive"
          >
            <div className="flex items-center gap-1.5 font-semibold">
              <AlertTriangleIcon className="size-3.5 shrink-0" />
              <span>Security warning — agent-writable or unverified target</span>
            </div>
            <ul className="list-disc space-y-1 pl-4">
              {riskWarnings.map((warning) => (
                <li key={`${warning.code}-${warning.path ?? warning.message}`}>
                  <span>{warning.message}</span>
                  {warning.path && (
                    <>
                      {" "}
                      <code className="break-all rounded bg-destructive/15 px-1 py-0.5 font-mono">
                        {warning.path}
                      </code>
                    </>
                  )}
                </li>
              ))}
            </ul>
          </div>
        )}

        <div className="flex flex-col gap-1">
          <div className="flex flex-wrap items-center gap-2">
            <span className="text-muted-foreground">{isSudo ? "Command:" : "Target:"}</span>
            <code className="break-all rounded bg-muted px-1.5 py-0.5 font-mono text-foreground">
              {request.target}
            </code>
          </div>
          {isSudo && execConstraints?.cwd && (
            <div className="flex flex-wrap items-center gap-2 text-xs">
              <span className="text-muted-foreground">Working directory:</span>
              <code
                data-testid="hard-approval-cwd"
                className="break-all rounded bg-muted px-1.5 py-0.5 font-mono text-foreground"
              >
                {execConstraints.cwd}
              </code>
            </div>
          )}
          {request.reason && <p className="text-foreground">{request.reason}</p>}
          <div className="flex flex-wrap items-center gap-3 text-xs text-muted-foreground">
            {isSudo && (
              <span>
                Run as:{" "}
                <code className="font-mono text-foreground">
                  root (uid {execConstraints?.ruid ?? 0})
                </code>
              </span>
            )}
            {request.session_id && (
              <span>
                Session:{" "}
                <Link
                  to={`/c/${request.session_id}`}
                  componentId="hard_approval.open_session"
                  className="font-medium text-foreground underline-offset-2 hover:underline"
                >
                  {request.session_id}
                </Link>
              </span>
            )}
            {request.host_id && (
              <span data-testid="hard-approval-host" title={request.host_id}>
                Host:{" "}
                {request.host_name ? (
                  <span className="font-medium text-foreground">{request.host_name}</span>
                ) : (
                  <code className="font-mono text-foreground">{request.host_id}</code>
                )}
              </span>
            )}
            {request.caller_uid != null && (
              <span>
                Caller UID: <code className="font-mono text-foreground">{request.caller_uid}</code>
              </span>
            )}
            {request.caller_pid != null && (
              <span>
                PID: <code className="font-mono text-foreground">{request.caller_pid}</code>
              </span>
            )}
            {request.harness && (
              <span>
                Harness: <span className="text-foreground">{request.harness}</span>
              </span>
            )}
          </div>
        </div>

        {!isSudo && request.arguments_preview && request.arguments_preview !== "{}" && (
          <pre className="max-h-40 overflow-y-auto rounded bg-muted px-2 py-1.5 font-mono text-xs whitespace-pre-wrap break-words text-foreground">
            {request.arguments_preview}
          </pre>
        )}

        {resolved ? (
          <p
            className="text-sm font-medium text-muted-foreground"
            data-testid="hard-approval-resolved"
          >
            {resolved === "approved"
              ? `Approved (${DURATION_LABELS[duration]}, ${SCOPE_LABELS[scope]}${
                  targetPattern ? `, ${targetPattern}` : ""
                })`
              : "Denied"}
          </p>
        ) : (
          <>
            <div className="flex flex-col gap-2">
              {targetOptions.length > 1 && (
                <div
                  role="radiogroup"
                  aria-label="Grant covers"
                  className="flex flex-wrap items-center gap-1.5"
                >
                  <span className="mr-1 text-xs font-medium text-muted-foreground">Covers:</span>
                  {targetOptions.map((option) => (
                    <Button
                      key={option.target_pattern}
                      type="button"
                      size="sm"
                      variant={targetPattern === option.target_pattern ? "default" : "outline"}
                      role="radio"
                      aria-checked={targetPattern === option.target_pattern}
                      disabled={busy !== null}
                      onClick={() => setTargetPattern(option.target_pattern)}
                      componentId={`hard_approval.target.${option.kind}`}
                    >
                      {option.label}
                    </Button>
                  ))}
                </div>
              )}
              <div
                role="radiogroup"
                aria-label="Grant duration"
                className="flex flex-wrap items-center gap-1.5"
              >
                <span className="mr-1 text-xs font-medium text-muted-foreground">Duration:</span>
                {durations.map((option) => (
                  <Button
                    key={option}
                    type="button"
                    size="sm"
                    variant={duration === option ? "default" : "outline"}
                    role="radio"
                    aria-checked={duration === option}
                    disabled={busy !== null}
                    onClick={() => setDuration(option)}
                    componentId={`hard_approval.duration.${option}`}
                  >
                    {DURATION_LABELS[option]}
                  </Button>
                ))}
              </div>

              <div
                role="radiogroup"
                aria-label="Grant scope"
                className="flex flex-wrap items-center gap-1.5"
              >
                <span className="mr-1 text-xs font-medium text-muted-foreground">Scope:</span>
                {scopes.map((option) => (
                  <Button
                    key={option}
                    type="button"
                    size="sm"
                    variant={scope === option ? "default" : "outline"}
                    role="radio"
                    aria-checked={scope === option}
                    disabled={busy !== null}
                    onClick={() => setScope(option)}
                    componentId={`hard_approval.scope.${option}`}
                  >
                    {SCOPE_LABELS[option]}
                  </Button>
                ))}
              </div>
            </div>

            {error && (
              <p role="alert" className="text-xs text-destructive">
                {error}
              </p>
            )}

            {showPassword && hasPassword && (
              <form
                onSubmit={(e) => void handlePasswordApprove(e)}
                className="flex flex-wrap items-center gap-2"
              >
                <label htmlFor={`hard-approval-password-${request.id}`} className="sr-only">
                  Account password
                </label>
                <Input
                  id={`hard-approval-password-${request.id}`}
                  type="password"
                  autoComplete="current-password"
                  placeholder="Account password"
                  value={password}
                  onChange={(e) => setPassword(e.target.value)}
                  disabled={busy !== null}
                  required
                  className="h-8 w-56"
                />
                <Button
                  type="submit"
                  size="sm"
                  disabled={busy !== null || !password}
                  componentId="hard_approval.approve_password_submit"
                >
                  {busy === "password" ? "Checking…" : "Confirm"}
                </Button>
              </form>
            )}

            <div className="flex flex-wrap items-center gap-2 pt-1">
              {hasPasskey && (
                <Button
                  type="button"
                  size="sm"
                  disabled={busy !== null}
                  onClick={() => void handleApprove()}
                  componentId="hard_approval.approve"
                >
                  <KeyRoundIcon className="mr-1.5 size-3.5" />
                  {busy === "passkey" ? "Waiting for passkey…" : "Approve with passkey"}
                </Button>
              )}
              {hasOidc && (
                <Button
                  type="button"
                  size="sm"
                  variant={hasPasskey ? "outline" : "default"}
                  disabled={busy !== null}
                  onClick={() => void handleOidcApprove()}
                  componentId="hard_approval.approve_oidc"
                >
                  <LogInIcon className="mr-1.5 size-3.5" />
                  {busy === "oidc" ? "Signing in…" : "Approve with sign-in"}
                </Button>
              )}
              {hasPassword && !showPassword && (
                <Button
                  type="button"
                  size="sm"
                  variant={hasPasskey || hasOidc ? "outline" : "default"}
                  disabled={busy !== null}
                  onClick={() => setShowPassword(true)}
                  componentId="hard_approval.approve_password"
                >
                  <LockKeyholeIcon className="mr-1.5 size-3.5" />
                  Approve with password
                </Button>
              )}
              <Button
                type="button"
                size="sm"
                variant="outline"
                disabled={busy !== null}
                onClick={() => void handleDeny()}
                componentId="hard_approval.deny"
              >
                <XIcon className="mr-1.5 size-3.5" />
                {busy === "denying" ? "Denying…" : "Deny"}
              </Button>
            </div>
          </>
        )}
      </AlertDescription>
    </Alert>
  );
}
