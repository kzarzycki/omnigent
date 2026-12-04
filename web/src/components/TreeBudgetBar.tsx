import { GaugeIcon } from "lucide-react";
import { useEffect, useState } from "react";
import { Button } from "@/components/ui/button";
import {
  clearTreeBudget,
  getTreeBudget,
  setTreeBudget,
  type BudgetTtl,
  type TreeBudget,
} from "@/lib/circuitBreakerApi";
import { describeBudget } from "@/lib/circuitBreakerFormat";
import { useChatStore } from "@/store/chatStore";

const TTLS: readonly BudgetTtl[] = ["30m", "2h", "8h", "24h"];

function errorMessage(error: unknown): string {
  return error instanceof Error && error.message ? error.message : "The request failed.";
}

export interface TreeBudgetBarProps {
  /** The root session of the viewed spawn tree; the budget belongs to the whole tree. */
  rootSessionId: string;
}

/**
 * Shows the approved burn-rate budget of the session's spawn tree (who approved it and when it
 * ends, with Revoke), or a small control to approve a higher limit up front, before the tree
 * trips the default. Setting one is an owner-only call; the server refuses an agent's.
 */
export function TreeBudgetBar({ rootSessionId }: TreeBudgetBarProps) {
  const [budget, setBudget] = useState<TreeBudget | null>(null);
  const [open, setOpen] = useState(false);
  const [limit, setLimit] = useState("");
  const [ttl, setTtl] = useState<BudgetTtl>("2h");
  const [exempt, setExempt] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // A grant or revoke made elsewhere (resume with a raise, another tab) arrives on the stream.
  const lastEvent = useChatStore((s) => s.circuitBreaker);

  // A different tree starts from a clean slate, and an answer for the previous one is dropped.
  useEffect(() => {
    setBudget(null);
    setOpen(false);
    setError(null);
  }, [rootSessionId]);

  useEffect(() => {
    let cancelled = false;
    getTreeBudget(rootSessionId).then(
      (found) => {
        if (!cancelled) setBudget(found);
      },
      () => {
        // The bar is a convenience; without the budget it shows the "set" control only.
      },
    );
    return () => {
      cancelled = true;
    };
  }, [rootSessionId, lastEvent]);

  const submit = async () => {
    const usd = Number(limit);
    if (!exempt && !(usd > 0)) {
      setError("Enter a USD limit above the current one.");
      return;
    }
    setBusy(true);
    setError(null);
    try {
      setBudget(
        await setTreeBudget(
          rootSessionId,
          exempt ? { exempt: true, ttl } : { limit_usd: usd, ttl },
        ),
      );
      setOpen(false);
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setBusy(false);
    }
  };

  const revoke = async () => {
    setBusy(true);
    setError(null);
    try {
      await clearTreeBudget(rootSessionId);
      setBudget(null);
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setBusy(false);
    }
  };

  if (budget) {
    return (
      <div
        data-testid="tree-budget-bar"
        className="mx-3 mb-2 flex flex-wrap items-center gap-2 rounded-xl border border-border bg-muted/40 px-3 py-1.5 text-ui"
      >
        <GaugeIcon aria-hidden className="size-4 shrink-0 text-muted-foreground" />
        <span className="min-w-0 flex-1 break-words" data-testid="tree-budget-text">
          {describeBudget(budget)}
        </span>
        <Button
          type="button"
          size="xs"
          variant="outline"
          disabled={busy}
          onClick={() => void revoke()}
          componentId="chat.tree_budget.revoke"
        >
          Revoke
        </Button>
        {error !== null && (
          <p role="alert" className="w-full text-sm text-destructive">
            {error}
          </p>
        )}
      </div>
    );
  }

  if (!open) {
    return (
      <div className="mx-3 mb-1 flex justify-end">
        <Button
          type="button"
          size="xs"
          variant="ghost"
          onClick={() => setOpen(true)}
          componentId="chat.tree_budget.open"
        >
          Set burn-rate budget
        </Button>
      </div>
    );
  }

  return (
    <div
      data-testid="tree-budget-form"
      className="mx-3 mb-2 flex flex-wrap items-center gap-2 rounded-xl border border-border bg-muted/40 px-3 py-2 text-ui"
    >
      <GaugeIcon aria-hidden className="size-4 shrink-0 text-muted-foreground" />
      <label className="flex items-center gap-1">
        <span>Limit (USD)</span>
        <input
          type="number"
          min="0"
          step="any"
          inputMode="decimal"
          aria-label="Budget limit in USD"
          className="w-20 rounded-md border border-border bg-background px-2 py-0.5"
          value={limit}
          disabled={exempt || busy}
          onChange={(event) => setLimit(event.target.value)}
        />
      </label>
      <label className="flex items-center gap-1">
        <input
          type="checkbox"
          checked={exempt}
          disabled={busy}
          onChange={(event) => setExempt(event.target.checked)}
        />
        <span>Exempt from the limit</span>
      </label>
      <label className="flex items-center gap-1">
        <span>For</span>
        <select
          aria-label="Budget duration"
          className="rounded-md border border-border bg-background px-1 py-0.5"
          value={ttl}
          disabled={busy}
          onChange={(event) => setTtl(event.target.value as BudgetTtl)}
        >
          {TTLS.map((value) => (
            <option key={value} value={value}>
              {value}
            </option>
          ))}
        </select>
      </label>
      <Button
        type="button"
        size="xs"
        disabled={busy}
        onClick={() => void submit()}
        componentId="chat.tree_budget.approve"
      >
        Approve
      </Button>
      <Button
        type="button"
        size="xs"
        variant="ghost"
        disabled={busy}
        onClick={() => setOpen(false)}
        componentId="chat.tree_budget.cancel"
      >
        Cancel
      </Button>
      {error !== null && (
        <p role="alert" className="w-full text-sm text-destructive">
          {error}
        </p>
      )}
    </div>
  );
}
