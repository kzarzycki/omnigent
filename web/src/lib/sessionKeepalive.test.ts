import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { FALLBACK_SERVER_INFO, type ServerInfo } from "./capabilities";

const fetchSignedInUserId = vi.fn();
vi.mock("./identity", () => ({ fetchSignedInUserId: () => fetchSignedInUserId() }));

const HOUR = 60 * 60 * 1000;
const info = (on: boolean): ServerInfo => ({
  ...FALLBACK_SERVER_INFO,
  features: { sliding_browser_sessions: on },
});

let stop: (() => void) | undefined;

function show(state: "visible" | "hidden") {
  vi.spyOn(document, "visibilityState", "get").mockReturnValue(state);
  document.dispatchEvent(new Event("visibilitychange"));
}

async function open(on = true) {
  const { followSessionRenewalGate } = await import("./sessionKeepalive");
  stop = followSessionRenewalGate(info(on));
  return followSessionRenewalGate;
}

beforeEach(() => {
  vi.resetModules();
  vi.useFakeTimers();
  fetchSignedInUserId.mockReset().mockResolvedValue("alice");
  show("visible");
});

afterEach(() => {
  stop?.();
  vi.useRealTimers();
  vi.restoreAllMocks();
});

describe("followSessionRenewalGate", () => {
  it("asks again every 12 hours while the page is visible", async () => {
    await open();
    await vi.advanceTimersByTimeAsync(12 * HOUR - 1);
    expect(fetchSignedInUserId).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(1);
    expect(fetchSignedInUserId).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(12 * HOUR);
    expect(fetchSignedInUserId).toHaveBeenCalledTimes(2);
  });

  it("does not ask while hidden, and asks as soon as an overdue page is shown", async () => {
    await open();
    show("hidden");
    await vi.advanceTimersByTimeAsync(48 * HOUR);
    expect(fetchSignedInUserId).not.toHaveBeenCalled();
    show("visible");
    expect(fetchSignedInUserId).toHaveBeenCalledTimes(1);
  });

  it("asks at the next check when the server could not answer", async () => {
    fetchSignedInUserId.mockResolvedValueOnce(undefined).mockRejectedValueOnce(new Error("down"));
    await open();
    await vi.advanceTimersByTimeAsync(12 * HOUR + 30 * 60 * 1000);
    expect(fetchSignedInUserId).toHaveBeenCalledTimes(3);
    await vi.advanceTimersByTimeAsync(HOUR);
    expect(fetchSignedInUserId).toHaveBeenCalledTimes(3);
  });

  it("starts nothing while the flag is off, and stops when it turns off", async () => {
    const follow = await open(false);
    expect(stop).toBeUndefined();
    expect(vi.getTimerCount()).toBe(0);
    follow(info(true))!();
    expect(vi.getTimerCount()).toBe(0);
    await vi.advanceTimersByTimeAsync(48 * HOUR);
    show("visible");
    expect(fetchSignedInUserId).not.toHaveBeenCalled();
  });

  it("waits for an answer on its way before a sign-out, then never asks again", async () => {
    let answer!: (user: string) => void;
    fetchSignedInUserId.mockReturnValueOnce(
      new Promise((resolve) => {
        answer = resolve;
      }),
    );
    await open();
    await vi.advanceTimersByTimeAsync(12 * HOUR);
    const { endSessionRenewal } = await import("./sessionKeepalive");
    let ended = false;
    const ending = endSessionRenewal().then(() => (ended = true));
    await vi.advanceTimersByTimeAsync(1000);
    expect(ended).toBe(false);
    answer("alice");
    await ending;
    await vi.advanceTimersByTimeAsync(48 * HOUR);
    show("visible");
    expect(fetchSignedInUserId).toHaveBeenCalledTimes(1);
  });

  it("keeps counting from the last ask when the server info is refreshed", async () => {
    const follow = await open();
    await vi.advanceTimersByTimeAsync(11 * HOUR);
    stop!();
    stop = follow(info(true));
    await vi.advanceTimersByTimeAsync(HOUR);
    expect(fetchSignedInUserId).toHaveBeenCalledTimes(1);
  });
});
