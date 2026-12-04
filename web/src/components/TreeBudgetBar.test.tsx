import userEvent from "@testing-library/user-event";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  clearTreeBudget,
  getCircuitBreakerStatus,
  setTreeBudget,
  type CircuitBreakerStatus,
  type TreeBudget,
} from "@/lib/circuitBreakerApi";
import { useChatStore } from "@/store/chatStore";
import { TreeBudgetBar } from "./TreeBudgetBar";

vi.mock("@/lib/circuitBreakerApi", () => ({
  getCircuitBreakerStatus: vi.fn(),
  setTreeBudget: vi.fn(),
  clearTreeBudget: vi.fn(),
}));

const BUDGET: TreeBudget = {
  trip_id: "root",
  session_title: null,
  limit_usd: 15,
  exempt: false,
  granted_by: "alice",
  granted_at: 1_700_000_000,
  expires_at: 1_700_007_200,
  description: "$15.00 limit",
};

function status(budgets: TreeBudget[]): CircuitBreakerStatus {
  return {
    mode: "enforce",
    ceiling: false,
    thresholds: { session: {}, user: {} },
    trips: [],
    snoozes: [],
    budgets,
  };
}

beforeEach(() => {
  vi.mocked(getCircuitBreakerStatus).mockResolvedValue(status([]));
  vi.mocked(setTreeBudget).mockResolvedValue(BUDGET);
  vi.mocked(clearTreeBudget).mockResolvedValue({
    trip_id: "root",
    lifted: true,
    snoozed_until: null,
  });
});

afterEach(() => {
  cleanup();
  useChatStore.setState({ circuitBreaker: null });
  vi.clearAllMocks();
});

describe("TreeBudgetBar", () => {
  it("approves an upfront USD limit for the whole tree", async () => {
    render(<TreeBudgetBar rootSessionId="root" />);

    await userEvent.click(await screen.findByRole("button", { name: "Set burn-rate budget" }));
    await userEvent.type(screen.getByLabelText("Budget limit in USD"), "15");
    await userEvent.selectOptions(screen.getByLabelText("Budget duration"), "8h");
    await userEvent.click(screen.getByRole("button", { name: "Approve" }));

    await waitFor(() =>
      expect(setTreeBudget).toHaveBeenCalledWith("root", { limit_usd: 15, ttl: "8h" }),
    );
    const text = await screen.findByTestId("tree-budget-text");
    expect(text).toHaveTextContent("$15.00 limit");
    expect(text).toHaveTextContent("approved by alice");
  });

  it("can approve an exemption instead of a number", async () => {
    render(<TreeBudgetBar rootSessionId="root" />);

    await userEvent.click(await screen.findByRole("button", { name: "Set burn-rate budget" }));
    await userEvent.click(screen.getByLabelText("Exempt from the limit"));
    expect(screen.getByLabelText("Budget limit in USD")).toBeDisabled();
    await userEvent.click(screen.getByRole("button", { name: "Approve" }));

    await waitFor(() =>
      expect(setTreeBudget).toHaveBeenCalledWith("root", { exempt: true, ttl: "2h" }),
    );
  });

  it("asks for a limit before calling the server", async () => {
    render(<TreeBudgetBar rootSessionId="root" />);

    await userEvent.click(await screen.findByRole("button", { name: "Set burn-rate budget" }));
    await userEvent.click(screen.getByRole("button", { name: "Approve" }));

    expect(await screen.findByRole("alert")).toHaveTextContent("Enter a USD limit");
    expect(setTreeBudget).not.toHaveBeenCalled();
  });

  it("shows the server's refusal and keeps the form open", async () => {
    vi.mocked(setTreeBudget).mockRejectedValue(new Error("a budget may be at most 20 times"));
    render(<TreeBudgetBar rootSessionId="root" />);

    await userEvent.click(await screen.findByRole("button", { name: "Set burn-rate budget" }));
    await userEvent.type(screen.getByLabelText("Budget limit in USD"), "500");
    await userEvent.click(screen.getByRole("button", { name: "Approve" }));

    expect(await screen.findByRole("alert")).toHaveTextContent("at most 20 times");
    expect(screen.getByTestId("tree-budget-form")).toBeInTheDocument();
  });

  it("shows an active budget with who approved it, and revokes it", async () => {
    vi.mocked(getCircuitBreakerStatus).mockResolvedValue(
      status([BUDGET, { ...BUDGET, trip_id: "another-root" }]),
    );
    render(<TreeBudgetBar rootSessionId="root" />);

    expect(await screen.findByTestId("tree-budget-text")).toHaveTextContent(
      "Budget: $15.00 limit until",
    );
    expect(screen.getByTestId("tree-budget-text")).toHaveTextContent("approved by alice");
    await userEvent.click(screen.getByRole("button", { name: "Revoke" }));

    await waitFor(() => expect(clearTreeBudget).toHaveBeenCalledWith("root"));
    expect(await screen.findByRole("button", { name: "Set burn-rate budget" })).toBeInTheDocument();
  });

  it("shows no budget when only another tree has one", async () => {
    vi.mocked(getCircuitBreakerStatus).mockResolvedValue(
      status([{ ...BUDGET, trip_id: "another-root" }]),
    );
    render(<TreeBudgetBar rootSessionId="root" />);

    expect(await screen.findByRole("button", { name: "Set burn-rate budget" })).toBeInTheDocument();
    expect(screen.queryByTestId("tree-budget-bar")).not.toBeInTheDocument();
  });
});
