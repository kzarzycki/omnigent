import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { Conversation } from "@/hooks/useConversations";
import { type InboxItem, collectInboxItems } from "@/lib/inbox";
import { resetLocalElicitationResolutionsForTests } from "@/lib/localElicitationResolutions";
import * as sessionsApi from "@/lib/sessionsApi";

import {
  pendingSnapshotRefetchDelayMs,
  useApprovalVerdicts,
  usePendingApprovalItems,
} from "./pendingApprovals";

vi.mock("@/lib/sessionsApi", async (importActual) => ({
  ...(await importActual<typeof sessionsApi>()),
  approve: vi.fn(),
  getSession: vi.fn(),
}));

function conversation(): Conversation {
  return {
    id: "sess_1",
    title: "Deploy check",
    updated_at: 1_700_000_000,
    created_at: 1_700_000_000,
    pending_elicitations_count: 1,
  } as Conversation;
}

/** One waiting prompt under `elicitationId`, asking about `message`. */
function promptItems(elicitationId: string, message: string): InboxItem[] {
  return collectInboxItems([
    {
      row: conversation(),
      pendingElicitations: [
        { elicitation_id: elicitationId, params: { message, mode: "form", requested_schema: {} } },
      ],
    },
  ]);
}

const wrapper = ({ children }: { children: ReactNode }) => (
  <QueryClientProvider client={new QueryClient()}>{children}</QueryClientProvider>
);

/** A promise the test settles by hand, to land a late rejection. */
function deferred() {
  let reject!: (error: unknown) => void;
  const promise = new Promise((_resolve, fail) => {
    reject = fail;
  });
  return { promise, reject };
}

afterEach(() => {
  resetLocalElicitationResolutionsForTests();
  vi.mocked(sessionsApi.approve).mockReset();
  vi.mocked(sessionsApi.getSession).mockReset();
  vi.useRealTimers();
});

describe("usePendingApprovalItems — unsettled snapshot re-reads", () => {
  it("doubles the delay from 1 s and caps it at 15 s", () => {
    const delays = [1, 2, 3, 4, 5, 6, 10].map(pendingSnapshotRefetchDelayMs);
    expect(delays).toEqual([1000, 2000, 4000, 8000, 15_000, 15_000, 15_000]);
  });

  it("backs off re-reading a snapshot that still lists no prompts", async () => {
    vi.useFakeTimers();
    vi.mocked(sessionsApi.getSession).mockResolvedValue({
      pendingElicitations: [],
    } as unknown as Awaited<ReturnType<typeof sessionsApi.getSession>>);
    renderHook(() => usePendingApprovalItems([conversation()]), { wrapper });
    const reads = () => vi.mocked(sessionsApi.getSession).mock.calls.length;

    await vi.advanceTimersByTimeAsync(0);
    expect(reads()).toBe(1);
    // Re-reads land 1 s, 2 s, 4 s and 8 s apart, then every 15 s.
    await vi.advanceTimersByTimeAsync(1000);
    expect(reads()).toBe(2);
    await vi.advanceTimersByTimeAsync(2000);
    expect(reads()).toBe(3);
    await vi.advanceTimersByTimeAsync(4000);
    expect(reads()).toBe(4);
    await vi.advanceTimersByTimeAsync(8000);
    expect(reads()).toBe(5);
    await vi.advanceTimersByTimeAsync(14_999);
    expect(reads()).toBe(5);
    await vi.advanceTimersByTimeAsync(1);
    expect(reads()).toBe(6);
  });

  it("restarts at 1 s when the session row changes", async () => {
    vi.useFakeTimers();
    vi.mocked(sessionsApi.getSession).mockResolvedValue({
      pendingElicitations: [],
    } as unknown as Awaited<ReturnType<typeof sessionsApi.getSession>>);
    // One client across rerenders, so only the row change can reset the schedule.
    const queryClient = new QueryClient();
    const { rerender } = renderHook(({ rows }) => usePendingApprovalItems(rows), {
      wrapper: ({ children }: { children: ReactNode }) => (
        <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
      ),
      initialProps: { rows: [conversation()] },
    });
    const reads = () => vi.mocked(sessionsApi.getSession).mock.calls.length;
    // Reads at 0, 1 s and 3 s; the next is 4 s away.
    await vi.advanceTimersByTimeAsync(3000);
    expect(reads()).toBe(3);

    // An unchanged row keeps the current delay.
    rerender({ rows: [conversation()] });
    await vi.advanceTimersByTimeAsync(1000);
    expect(reads()).toBe(3);

    rerender({ rows: [{ ...conversation(), updated_at: 1_700_000_001 }] });
    await vi.advanceTimersByTimeAsync(0);
    expect(reads()).toBe(4);
    await vi.advanceTimersByTimeAsync(1000);
    expect(reads()).toBe(5);
  });

  it("does not refetch when updated_at ticks on a row carrying pending_elicitations_revision", async () => {
    vi.mocked(sessionsApi.getSession).mockResolvedValue({
      pendingElicitations: [
        {
          elicitation_id: "question_1",
          created_at: 1_700_000_000,
          params: { message: "Ship?", mode: "form", requestedSchema: {} },
        },
      ],
    } as unknown as Awaited<ReturnType<typeof sessionsApi.getSession>>);
    const queryClient = new QueryClient();
    const row = { ...conversation(), pending_elicitations_revision: 42 };
    const { result, rerender } = renderHook(({ rows }) => usePendingApprovalItems(rows), {
      wrapper: ({ children }: { children: ReactNode }) => (
        <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
      ),
      initialProps: { rows: [row] },
    });

    await waitFor(() => expect(result.current.items).toHaveLength(1));
    expect(sessionsApi.getSession).toHaveBeenCalledTimes(1);

    rerender({ rows: [{ ...row, updated_at: 1_700_000_500 }] });
    expect(sessionsApi.getSession).toHaveBeenCalledTimes(1);
    expect(result.current.items.map((i) => i.elicitation.elicitationId)).toEqual(["question_1"]);
  });

  it("keeps the previous snapshot mounted via placeholderData during a refetch and drops it on exit", async () => {
    const initialSnapshot = {
      pendingElicitations: [
        {
          elicitation_id: "question_1",
          created_at: 1_700_000_000,
          params: { message: "Ship?", mode: "form", requestedSchema: {} },
        },
      ],
    } as unknown as Awaited<ReturnType<typeof sessionsApi.getSession>>;
    vi.mocked(sessionsApi.getSession).mockResolvedValueOnce(initialSnapshot);
    const queryClient = new QueryClient();
    const { result, rerender } = renderHook(({ rows }) => usePendingApprovalItems(rows), {
      wrapper: ({ children }: { children: ReactNode }) => (
        <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
      ),
      initialProps: { rows: [conversation()] },
    });

    await waitFor(() => expect(result.current.items).toHaveLength(1));

    // A fallback updated_at tick starts an in-flight refetch; placeholderData keeps the card mounted.
    vi.mocked(sessionsApi.getSession).mockReturnValueOnce(new Promise(() => {}));
    rerender({ rows: [{ ...conversation(), updated_at: 1_700_000_005 }] });
    await waitFor(() => expect(sessionsApi.getSession).toHaveBeenCalledTimes(2));
    expect(result.current.items.map((i) => i.elicitation.elicitationId)).toEqual(["question_1"]);
    expect(result.current.placeholderRowIds.has("sess_1")).toBe(true);

    // Leaving the waiting set drops the cached snapshot so re-entering never shows stale prompts.
    rerender({ rows: [{ ...conversation(), pending_elicitations_count: 0 }] });
    expect(result.current.items).toHaveLength(0);

    vi.mocked(sessionsApi.getSession).mockReturnValueOnce(new Promise(() => {}));
    rerender({ rows: [{ ...conversation(), updated_at: 1_700_000_010 }] });
    expect(result.current.items).toHaveLength(0);
  });
});

describe("useApprovalVerdicts — send failures belong to their request", () => {
  it("shows a failed send for its own request and not for a request that reuses its prompt id", async () => {
    const first = promptItems("eli_1", "Run command A");
    const second = promptItems("eli_1", "Run command B");
    vi.mocked(sessionsApi.approve).mockRejectedValueOnce(new TypeError("Failed to fetch"));
    const { result, rerender } = renderHook(
      ({ items }: { items: InboxItem[] }) => useApprovalVerdicts(items, "1"),
      { initialProps: { items: first }, wrapper },
    );

    await act(async () => {
      result.current.makeSubmit(first[0]!)("eli_1", "accept");
    });
    await waitFor(() => expect(result.current.failureFor(first[0]!)).not.toBeNull());

    rerender({ items: second });
    expect(result.current.failureFor(second[0]!)).toBeNull();
  });

  it("drops a late rejection for a prompt id that now names a different request", async () => {
    const first = promptItems("eli_1", "Run command A");
    const second = promptItems("eli_1", "Run command B");
    const late = deferred();
    vi.mocked(sessionsApi.approve).mockReturnValueOnce(late.promise as never);
    const { result, rerender } = renderHook(
      ({ items }: { items: InboxItem[] }) => useApprovalVerdicts(items, "1"),
      { initialProps: { items: first }, wrapper },
    );

    await act(async () => {
      result.current.makeSubmit(first[0]!)("eli_1", "accept");
    });
    rerender({ items: second });
    await act(async () => {
      late.reject(new TypeError("Failed to fetch"));
    });

    expect(result.current.failureFor(second[0]!)).toBeNull();
    expect(result.current.failureFor(first[0]!)).toBeNull();
  });

  it("still shows a late rejection for the request that was sent", async () => {
    const first = promptItems("eli_1", "Run command A");
    const late = deferred();
    vi.mocked(sessionsApi.approve).mockReturnValueOnce(late.promise as never);
    const { result } = renderHook(
      ({ items }: { items: InboxItem[] }) => useApprovalVerdicts(items, "1"),
      { initialProps: { items: first }, wrapper },
    );

    await act(async () => {
      result.current.makeSubmit(first[0]!)("eli_1", "accept");
    });
    await act(async () => {
      late.reject(new TypeError("Failed to fetch"));
    });

    expect(result.current.failureFor(first[0]!)).toMatchObject({ reason: "offline" });
  });
});
