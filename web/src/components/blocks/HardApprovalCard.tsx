import { useEffect, useRef, useState } from "react";
import { AlertTriangleIcon, ShieldAlertIcon, XIcon } from "lucide-react";
import { ReauthMethods } from "@/components/blocks/ReauthMethods";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import {
  approveHardApproval,
  denyHardApproval,
  type ApprovalTargetOption,
  type PendingHardApproval,
} from "@/lib/approvalsApi";
import {
  forgetReturnedReauth,
  goToSignIn,
  proveWithPasskey,
  proveWithPassword,
  proveWithSignIn,
  returnedReauth,
  startSignIn,
  type ApprovalDuration,
  type ApprovalScope,
  type ReauthAction,
  type StepUpMethod,
} from "@/lib/reauth";
import { Link } from "@/lib/routing";
import { cn } from "@/lib/utils";

export const DURATION_LABELS: Record<ApprovalDuration, string> = {
  once: "Once",
  "1h": "1 hour",
  until_revoked: "Until revoked",
};

export const SCOPE_LABELS: Record<ApprovalScope, string> = {
  session: "This session",
  host: "This host",
  everywhere: "Everywhere",
};

export const ACTION_KIND_LABELS: Record<string, string> = {
  mcp_tool: "MCP tool",
  sudo: "Sudo",
  egress: "Network egress",
};

/** Warning codes that advise on how a command is written; they say nothing about the target's trust. */
const ADVISORY_WARNING_CODES = new Set(["shell_output_filter"]);

export interface HardApprovalCardProps {
  request: PendingHardApproval;
  onResolved?: (requestId: string, outcome: "approved" | "denied") => void;
  className?: string;
}

type Busy = StepUpMethod | "denying" | null;

export function HardApprovalCard({ request, onResolved, className }: HardApprovalCardProps) {
  const cardDurations: ApprovalDuration[] =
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

  // Network cards offer this exact request or the whole host for the same method, and sudo cards
  // the exact command or the template it matches; the first option (the exact request) is
  // preselected so a wider grant is a deliberate tap.
  const targetOptions = request.target_options ?? [];
  const firstDurations = targetOptions[0]?.available_durations ?? cardDurations;
  const initialDuration: ApprovalDuration = firstDurations.includes(request.default_duration)
    ? request.default_duration
    : firstDurations[0];
  const initialScope: ApprovalScope = scopes.includes(request.default_scope)
    ? request.default_scope
    : scopes[0];

  const [duration, setDuration] = useState<ApprovalDuration>(initialDuration);
  const [scope, setScope] = useState<ApprovalScope>(initialScope);
  const [targetPattern, setTargetPattern] = useState<string | undefined>(
    targetOptions[0]?.target_pattern,
  );
  const target = targetOptions.find((option) => option.target_pattern === targetPattern);
  const durations = target?.available_durations ?? cardDurations;
  const chooseTarget = (option: ApprovalTargetOption) => {
    setTargetPattern(option.target_pattern);
    const offered = option.available_durations ?? cardDurations;
    if (!offered.includes(duration)) setDuration(offered[0]);
  };
  const hasTemplate = targetOptions.some((option) => option.kind === "template");
  const verb = !hasTemplate
    ? "Approve"
    : target?.kind === "template"
      ? `Approve ${target.label}`
      : "Approve once";
  const targetBody = targetPattern ? { target_pattern: targetPattern } : {};
  const [busy, setBusy] = useState<Busy>(null);
  const [error, setError] = useState<string | null>(null);
  const [resolved, setResolved] = useState<"approved" | "denied" | null>(null);
  const resumedReauth = useRef(false);

  // Older servers send no methods and accept only passkeys.
  const methods: StepUpMethod[] = request.step_up_methods ?? ["passkey"];

  const choice: Extract<ReauthAction, { purpose: "approval" }> = {
    purpose: "approval",
    request_id: request.id,
    duration,
    scope,
    ...targetBody,
  };

  /** Approve with the proof `prove` gets, for exactly the options it was made for. */
  const approve = async (method: StepUpMethod, prove: () => Promise<string>, options = choice) => {
    setBusy(method);
    setError(null);
    try {
      const { purpose: _purpose, request_id: _requestId, ...granted } = options;
      await approveHardApproval(request.id, { ...granted, reauth_proof: await prove() });
      setResolved("approved");
      onResolved?.(request.id, "approved");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Approval failed");
    } finally {
      setBusy(null);
    }
  };

  // Back from an SSO re-authentication started on this card: finish the approval
  // with the choices made before leaving.
  useEffect(() => {
    if (resumedReauth.current) return;
    const returned = returnedReauth();
    if (returned?.pending.purpose !== "approval") return;
    const { challengeId, pending } = returned;
    if (pending.request_id !== request.id) return;
    resumedReauth.current = true;
    forgetReturnedReauth(challengeId);
    setDuration(pending.duration);
    setScope(pending.scope);
    setTargetPattern(pending.target_pattern);
    void approve("oidc", () => proveWithSignIn(challengeId), pending);
    // Runs once, for the page load the identity provider returned to.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [request.id]);

  const handleSignIn = async () => {
    setBusy("oidc");
    setError(null);
    try {
      goToSignIn(await startSignIn(choice));
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not start sign-in");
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
  const allWarnings = request.risk_warnings ?? [];
  const riskWarnings = allWarnings.filter((warning) => !ADVISORY_WARNING_CODES.has(warning.code));
  const hints = allWarnings.filter((warning) => ADVISORY_WARNING_CODES.has(warning.code));

  return (
    <Alert data-testid="hard-approval-card" className={cn("flex flex-col gap-3", className)}>
      <AlertTitle className="flex flex-wrap items-center gap-2 text-ui">
        <ShieldAlertIcon className="size-4 text-status-yellow" />
        <span>
          {methods.length === 1 && methods[0] === "passkey"
            ? "Passkey approval required"
            : "Approval required"}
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
        {hints.length > 0 && (
          <div
            data-testid="hard-approval-hints"
            className="flex flex-col gap-1 rounded-md border bg-muted/50 px-3 py-2 text-xs text-muted-foreground"
          >
            <span className="font-semibold">Hint</span>
            {hints.map((hint) => (
              <span key={hint.code} className="break-words">
                {hint.message}
              </span>
            ))}
          </div>
        )}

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
                  targetPattern
                    ? `, ${target?.kind === "template" ? target.label : targetPattern}`
                    : ""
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
                      onClick={() => chooseTarget(option)}
                      componentId={`hard_approval.target.${option.kind}`}
                    >
                      {option.label}
                    </Button>
                  ))}
                </div>
              )}
              {target?.description && (
                <p
                  data-testid="hard-approval-target-description"
                  className="text-xs text-muted-foreground"
                >
                  {target.description}
                </p>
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

            <ReauthMethods
              methods={methods}
              verb={verb}
              busy={busy === "denying" ? null : busy}
              disabled={busy !== null}
              id={request.id}
              componentIdPrefix="hard_approval.approve"
              onPasskey={() => void approve("passkey", () => proveWithPasskey(choice))}
              onSignIn={() => void handleSignIn()}
              onPassword={(password) =>
                void approve("password", () => proveWithPassword(choice, password))
              }
            >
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
            </ReauthMethods>
          </>
        )}
      </AlertDescription>
    </Alert>
  );
}
