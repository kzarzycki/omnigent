import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { authenticatedFetch } from "@/lib/identity";
import { describeUpgradeResult } from "@/lib/modelUpgradeApi";
import { parseModelUpgradeCard } from "@/lib/proactiveInbox";
import { ModelUpgradeCard } from "./ModelUpgradeCard";

vi.mock("@/lib/identity", async (importActual) => ({
  ...(await importActual<Record<string, unknown>>()),
  authenticatedFetch: vi.fn(),
}));

const card = { family: "opus", label: "Opus 5.1" };

function reply(status: number, body: unknown) {
  vi.mocked(authenticatedFetch).mockResolvedValue(
    new Response(JSON.stringify(body), {
      status,
      headers: { "Content-Type": "application/json" },
    }),
  );
}

beforeEach(() => vi.mocked(authenticatedFetch).mockReset());
afterEach(cleanup);

it.each([
  ["Upgrade to Opus 5.1", "upgrade", "Moving new sessions and 2 open sessions to Opus 5.1."],
  ["Keep current version", "keep", "Keeping your current version of opus."],
])("%s sends one answer and reports what changed", async (button, decision, summary) => {
  const upgraded = decision === "upgrade";
  reply(200, { decision, defaults_updated: upgraded, sessions_updated: upgraded ? 2 : 0 });
  const onAnswered = vi.fn();
  render(<ModelUpgradeCard itemId="sug_1" card={card} onAnswered={onAnswered} />);

  fireEvent.click(screen.getByRole("button", { name: button }));
  fireEvent.click(screen.getByRole("button", { name: button }));

  await waitFor(() => expect(onAnswered).toHaveBeenCalledWith(decision, summary));
  expect(authenticatedFetch).toHaveBeenCalledTimes(1);
  const [url, init] = vi.mocked(authenticatedFetch).mock.calls[0]!;
  expect(url).toBe("/v1/model-upgrades/sug_1");
  expect(JSON.parse(String(init?.body))).toEqual({ decision });
});

it("shows a failure and lets the owner try again", async () => {
  reply(409, { error: { message: "No connected machine offers Opus 5.1 right now." } });
  const onAnswered = vi.fn();
  render(<ModelUpgradeCard itemId="sug_1" card={card} onAnswered={onAnswered} />);

  fireEvent.click(screen.getByRole("button", { name: "Upgrade to Opus 5.1" }));

  expect(await screen.findByRole("alert")).toHaveTextContent("No connected machine offers");
  expect(screen.getByRole("button", { name: "Upgrade to Opus 5.1" })).toBeEnabled();
  expect(onAnswered).not.toHaveBeenCalled();
});

it("reads the offer from its media block and rejects a malformed one", () => {
  expect(parseModelUpgradeCard({ ...card, sessions: [] })).toEqual(card);
  expect(parseModelUpgradeCard({ family: "opus" })).toBeNull();
  expect(parseModelUpgradeCard("opus")).toBeNull();
});

it("says when nothing was left to move", () => {
  expect(
    describeUpgradeResult(card, {
      decision: "upgrade",
      defaults_updated: false,
      sessions_updated: 0,
    }),
  ).toBe("Everything already uses Opus 5.1.");
});
