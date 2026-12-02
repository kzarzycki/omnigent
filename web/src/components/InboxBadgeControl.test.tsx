import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { toast } from "sonner";
import { MemoryRouter } from "react-router-dom";

import { InboxBadgeControl } from "./InboxBadgeControl";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { getInboxBadge, saveInboxBadge } from "@/lib/inboxBadgeApi";

vi.mock("@/lib/inboxBadgeApi", () => ({ getInboxBadge: vi.fn(), saveInboxBadge: vi.fn() }));
vi.mock("@/hooks/useViewerId", () => ({ useViewerId: () => "alice" }));
vi.mock("sonner", () => ({ toast: { success: vi.fn(), error: vi.fn() } }));

const getMock = vi.mocked(getInboxBadge);
const saveMock = vi.mocked(saveInboxBadge);

function renderControl() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const invalidate = vi.spyOn(client, "invalidateQueries");
  const view = render(<InboxBadgeControl />, {
    wrapper: ({ children }) => (
      <QueryClientProvider client={client}>
        <CapabilitiesProvider info={FALLBACK_SERVER_INFO}>
          <MemoryRouter>{children}</MemoryRouter>
        </CapabilitiesProvider>
      </QueryClientProvider>
    ),
  });
  return { ...view, invalidate };
}

async function loadedChoice(name: string): Promise<HTMLElement> {
  const choice = await screen.findByRole("radio", { name });
  await waitFor(() => expect(choice).toBeEnabled());
  return choice;
}

beforeEach(() => {
  getMock.mockResolvedValue({ mode: null, default: "all", effective: "all" });
  saveMock.mockImplementation(async (mode) => ({
    mode,
    default: "all",
    effective: mode ?? "all",
  }));
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("InboxBadgeControl", () => {
  it("offers both choices and shows the one that applies", async () => {
    getMock.mockResolvedValue({
      mode: null,
      default: "approvals_only",
      effective: "approvals_only",
    });
    renderControl();

    expect(await loadedChoice("Questions & approvals")).toBeChecked();
    expect(screen.getByRole("radio", { name: "All unread" })).not.toBeChecked();
  });

  it("tells the user which choice the server default is", async () => {
    getMock.mockResolvedValue({ mode: "all", default: "approvals_only", effective: "all" });
    renderControl();

    await loadedChoice("All unread");
    expect(screen.getByTestId("inbox-badge-default")).toHaveTextContent(
      'This server\'s default is "Questions & approvals".',
    );
  });

  it("saves the choice to the server and refreshes the sidebar badge", async () => {
    const { invalidate } = renderControl();
    const questions = await loadedChoice("Questions & approvals");

    fireEvent.click(questions);

    await waitFor(() => expect(saveMock).toHaveBeenCalledWith("approvals_only"));
    await waitFor(() => expect(questions).toBeChecked());
    expect(invalidate).toHaveBeenCalledWith({
      queryKey: expect.arrayContaining(["inbox-badge", "alice"]),
    });
  });

  it("reports a failed save and keeps the old choice", async () => {
    saveMock.mockRejectedValue(new Error("boom"));
    renderControl();

    fireEvent.click(await loadedChoice("Questions & approvals"));

    await waitFor(() => expect(toast.error).toHaveBeenCalledWith(expect.stringContaining("boom")));
    expect(await loadedChoice("All unread")).toBeChecked();
  });

  it("shows a load error with Retry", async () => {
    getMock.mockRejectedValueOnce(new Error("down"));
    renderControl();

    expect(await screen.findByTestId("inbox-badge-status")).toHaveTextContent(
      "Couldn't load your Inbox badge setting.",
    );
    fireEvent.click(screen.getByTestId("inbox-badge-retry"));

    expect(await loadedChoice("All unread")).toBeChecked();
    expect(getMock).toHaveBeenCalledTimes(2);
  });
});
