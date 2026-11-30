import { useState } from "react";
import { KeyRoundIcon, ShieldAlertIcon, XIcon } from "lucide-react";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import {
  approveHardApproval,
  denyHardApproval,
  requestApprovalChallenge,
  type ApprovalDuration,
  type ApprovalScope,
  type PendingHardApproval,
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

export function HardApprovalCard({ request, onResolved, className }: HardApprovalCardProps) {
  const [duration, setDuration] = useState<ApprovalDuration>(request.default_duration ?? "once");
  const [scope, setScope] = useState<ApprovalScope>(request.default_scope ?? "session");
  const [busy, setBusy] = useState<"approving" | "denying" | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [resolved, setResolved] = useState<"approved" | "denied" | null>(null);

  const durations: ApprovalDuration[] =
    request.available_durations?.length > 0
      ? request.available_durations
      : ["once", "1h", "until_revoked"];
  const scopes: ApprovalScope[] =
    request.available_scopes?.length > 0
      ? request.available_scopes
      : request.host_id
        ? ["session", "host", "everywhere"]
        : ["session", "everywhere"];

  const handleApprove = async () => {
    setBusy("approving");
    setError(null);
    try {
      const challenge = await requestApprovalChallenge(request.id, {
        duration,
        scope,
      });
      const credential = await getPasskeyAssertion(challenge.options);
      await approveHardApproval(request.id, {
        challenge_id: challenge.challenge_id,
        duration,
        scope,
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

  return (
    <Alert data-testid="hard-approval-card" className={cn("flex flex-col gap-3", className)}>
      <AlertTitle className="flex flex-wrap items-center gap-2 text-ui">
        <ShieldAlertIcon className="size-4 text-status-yellow" />
        <span>Passkey approval required</span>
        <span className="rounded bg-muted px-1.5 py-0.5 text-xs font-normal text-muted-foreground">
          {actionLabel}
        </span>
      </AlertTitle>
      <AlertDescription className="flex flex-col gap-3 text-sm">
        <div className="flex flex-col gap-1">
          <div className="flex flex-wrap items-center gap-2">
            <span className="text-muted-foreground">Target:</span>
            <code className="break-all rounded bg-muted px-1.5 py-0.5 font-mono text-foreground">
              {request.target}
            </code>
          </div>
          {request.reason && <p className="text-foreground">{request.reason}</p>}
          <div className="flex flex-wrap items-center gap-3 text-xs text-muted-foreground">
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
              <span>
                Host: <code className="font-mono text-foreground">{request.host_id}</code>
              </span>
            )}
            {request.harness && (
              <span>
                Harness: <span className="text-foreground">{request.harness}</span>
              </span>
            )}
          </div>
        </div>

        {request.arguments_preview && request.arguments_preview !== "{}" && (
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
              ? `Approved (${DURATION_LABELS[duration]}, ${SCOPE_LABELS[scope]})`
              : "Denied"}
          </p>
        ) : (
          <>
            <div className="flex flex-col gap-2">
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

            <div className="flex flex-wrap items-center gap-2 pt-1">
              <Button
                type="button"
                size="sm"
                disabled={busy !== null}
                onClick={() => void handleApprove()}
                componentId="hard_approval.approve"
              >
                <KeyRoundIcon className="mr-1.5 size-3.5" />
                {busy === "approving" ? "Waiting for passkey…" : "Approve with passkey"}
              </Button>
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
