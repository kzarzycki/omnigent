import { useCallback, useEffect, useState } from "react";
import { KeyRoundIcon, ShieldCheckIcon, Trash2Icon } from "lucide-react";
import { PageScroll } from "@/components/PageScroll";
import { Button } from "@/components/ui/button";
import {
  listApprovalAudit,
  listApprovalGrants,
  revokeAllApprovalGrants,
  revokeApprovalGrant,
  type ApprovalAuditEvent,
  type ApprovalGrant,
} from "@/lib/approvalsApi";
import { Link } from "@/lib/routing";

function formatTimestamp(epochSeconds: number | null): string {
  if (epochSeconds === null) return "Never";
  return new Date(epochSeconds * 1000).toLocaleString();
}

function formatScope(grant: ApprovalGrant): string {
  if (grant.scope_type === "everywhere") return "Everywhere";
  if (grant.scope_type === "host") {
    return grant.scope_value ? `Host: ${grant.scope_value}` : "This host";
  }
  return grant.scope_value ? `Session: ${grant.scope_value}` : "This session";
}

function formatExpiry(grant: ApprovalGrant): string {
  if (grant.duration_kind === "until_revoked" || grant.expires_at === null) {
    return "Until revoked";
  }
  return formatTimestamp(grant.expires_at);
}

export function GrantsPage() {
  const [grants, setGrants] = useState<ApprovalGrant[]>([]);
  const [audit, setAudit] = useState<ApprovalAuditEvent[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [revokingId, setRevokingId] = useState<string | null>(null);
  const [revokingAll, setRevokingAll] = useState(false);

  const refresh = useCallback(async () => {
    setError(null);
    try {
      const [liveGrants, auditEvents] = await Promise.all([
        listApprovalGrants(),
        listApprovalAudit(50),
      ]);
      setGrants(liveGrants);
      setAudit(auditEvents);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load approval grants");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  const handleRevoke = async (grantId: string) => {
    setRevokingId(grantId);
    setError(null);
    try {
      await revokeApprovalGrant(grantId);
      setGrants((prev) => prev.filter((g) => g.id !== grantId));
      const auditEvents = await listApprovalAudit(50);
      setAudit(auditEvents);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to revoke grant");
    } finally {
      setRevokingId(null);
    }
  };

  const handleRevokeAll = async () => {
    setRevokingAll(true);
    setError(null);
    try {
      await revokeAllApprovalGrants();
      setGrants([]);
      const auditEvents = await listApprovalAudit(50);
      setAudit(auditEvents);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to revoke grants");
    } finally {
      setRevokingAll(false);
    }
  };

  return (
    <PageScroll
      maxWidthClassName="max-w-4xl"
      contentClassName="px-4 md:px-8 py-6"
      extraBottom="2.5rem"
    >
      <div className="flex flex-col gap-6">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="flex flex-col gap-1">
            <h1 className="flex items-center gap-2 text-lg font-semibold text-foreground">
              <ShieldCheckIcon className="size-5" />
              Approval Grants
            </h1>
            <p className="text-sm text-muted-foreground">
              Live passkey-signed grants currently authorizing agent actions. Revoking takes effect
              on the next request and needs no passkey.
            </p>
          </div>
          <div className="flex items-center gap-2">
            <Button asChild size="sm" variant="outline">
              <Link to="/settings/passkeys" componentId="grants.manage_passkeys">
                <KeyRoundIcon className="mr-1.5 size-3.5" />
                Manage passkeys
              </Link>
            </Button>
            {grants.length > 0 && (
              <Button
                type="button"
                size="sm"
                variant="outline"
                disabled={revokingAll}
                onClick={() => void handleRevokeAll()}
                componentId="grants.revoke_all"
              >
                <Trash2Icon className="mr-1.5 size-3.5" />
                {revokingAll ? "Revoking…" : "Revoke all"}
              </Button>
            )}
          </div>
        </div>

        {error && (
          <p
            role="alert"
            className="rounded-md border border-destructive/40 bg-destructive/10 px-3 py-2 text-sm text-destructive"
          >
            {error}
          </p>
        )}

        <section className="flex flex-col gap-3" aria-label="Live grants">
          <h2 className="text-sm font-medium text-foreground">Live grants</h2>
          {loading ? (
            <p className="text-sm text-muted-foreground">Loading grants…</p>
          ) : grants.length === 0 ? (
            <p className="rounded-md border border-border px-4 py-6 text-center text-sm text-muted-foreground">
              No live grants. Passkey approvals granted for 1 hour or until revoked will appear
              here.
            </p>
          ) : (
            <div className="flex flex-col divide-y divide-border rounded-md border border-border">
              {grants.map((grant) => (
                <div
                  key={grant.id}
                  data-testid={`grant-row-${grant.id}`}
                  className="flex flex-wrap items-center justify-between gap-3 px-4 py-3"
                >
                  <div className="flex min-w-0 flex-col gap-1">
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="rounded bg-muted px-1.5 py-0.5 text-xs text-muted-foreground">
                        {grant.action_kind}
                      </span>
                      <code className="break-all font-mono text-sm font-medium text-foreground">
                        {grant.template?.label ?? grant.target_pattern}
                      </code>
                    </div>
                    {grant.template && (
                      <p className="text-xs text-muted-foreground">{grant.template.description}</p>
                    )}
                    <div className="flex flex-wrap gap-x-4 gap-y-1 text-xs text-muted-foreground">
                      <span>Scope: {formatScope(grant)}</span>
                      {grant.exec_constraints?.cwd && (
                        <span>
                          cwd:{" "}
                          <code className="font-mono text-foreground">
                            {grant.exec_constraints.cwd}
                          </code>
                        </span>
                      )}
                      <span>Expires: {formatExpiry(grant)}</span>
                      <span>Approved: {formatTimestamp(grant.created_at)}</span>
                      <span>Last used: {formatTimestamp(grant.last_used_at)}</span>
                      <span>Uses: {grant.use_count}</span>
                    </div>
                  </div>
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    disabled={revokingId === grant.id || revokingAll}
                    onClick={() => void handleRevoke(grant.id)}
                    componentId={`grants.revoke.${grant.id}`}
                  >
                    {revokingId === grant.id ? "Revoking…" : "Revoke"}
                  </Button>
                </div>
              ))}
            </div>
          )}
        </section>

        <section className="flex flex-col gap-3" aria-label="Approval log">
          <h2 className="text-sm font-medium text-foreground">Recent approval log</h2>
          {audit.length === 0 ? (
            <p className="text-sm text-muted-foreground">No approval events recorded yet.</p>
          ) : (
            <div className="flex flex-col divide-y divide-border rounded-md border border-border">
              {audit.map((event) => (
                <div
                  key={event.id}
                  className="flex flex-wrap items-center justify-between gap-2 px-4 py-2 text-xs"
                >
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="rounded bg-muted px-1.5 py-0.5 font-medium text-foreground">
                      {event.event_type}
                    </span>
                    <code className="font-mono text-foreground">{event.target}</code>
                    {event.session_id && (
                      <span className="text-muted-foreground">session {event.session_id}</span>
                    )}
                    {event.host_id && (
                      <span className="text-muted-foreground">host {event.host_id}</span>
                    )}
                  </div>
                  <span className="text-muted-foreground">{formatTimestamp(event.created_at)}</span>
                </div>
              ))}
            </div>
          )}
        </section>
      </div>
    </PageScroll>
  );
}
