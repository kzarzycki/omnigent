import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  awaitReconnectDelay,
  HIDDEN_RECONNECT_JITTER_MS,
  HIDDEN_RECONNECT_MS,
  nextReconnectDelay,
  RECONNECT_BASE_MS,
  RECONNECT_MAX_MS,
  RECONNECT_STRETCH_AFTER,
  RECONNECT_STRETCHED_MAX_MS,
} from "./reconnectBackoff";
import { restoreNetwork, serveFromRemoteHost, setOnline } from "@/test/network";
import { noteRateLimited, resetRateLimitWindowForTests } from "./throttleWindow";

function setPageHidden(hidden: boolean): void {
  Object.defineProperty(document, "hidden", { configurable: true, get: () => hidden });
}

function fireVisibilityChange(): void {
  document.dispatchEvent(new Event("visibilitychange"));
}

afterEach(() => {
  Reflect.deleteProperty(document, "hidden");
  vi.restoreAllMocks();
});

describe("nextReconnectDelay", () => {
  it("ramps visible retries from the base to the cap with jitter", () => {
    vi.spyOn(Math, "random").mockReturnValue(0);
    expect(nextReconnectDelay(1, false)).toBe(RECONNECT_BASE_MS / 2);
    expect(nextReconnectDelay(2, false)).toBe(RECONNECT_BASE_MS);
    expect(nextReconnectDelay(12, false)).toBe(RECONNECT_MAX_MS / 2);
    vi.spyOn(Math, "random").mockReturnValue(0.999);
    expect(nextReconnectDelay(12, false)).toBeLessThan(RECONNECT_MAX_MS);
  });

  it("stretches every hidden retry, including the first, to the hidden cadence", () => {
    const floor = HIDDEN_RECONNECT_MS - HIDDEN_RECONNECT_JITTER_MS;
    for (const random of [0, 0.5, 0.999]) {
      vi.spyOn(Math, "random").mockReturnValue(random);
      for (const attempt of [1, 2, 12]) {
        const delay = nextReconnectDelay(attempt, true);
        expect(delay).toBeGreaterThan(floor);
        expect(delay).toBeLessThanOrEqual(HIDDEN_RECONNECT_MS);
      }
    }
  });

  it("reads the live document visibility by default", () => {
    setPageHidden(true);
    expect(nextReconnectDelay(1)).toBeGreaterThan(RECONNECT_MAX_MS);
    setPageHidden(false);
    expect(nextReconnectDelay(1)).toBeLessThanOrEqual(RECONNECT_BASE_MS);
  });
});

describe("nextReconnectDelay while offline", () => {
  afterEach(restoreNetwork);

  it("waits the stretched cadence, and the normal ramp once online", () => {
    serveFromRemoteHost();
    setOnline(false);
    expect(nextReconnectDelay(1, false)).toBeGreaterThanOrEqual(
      HIDDEN_RECONNECT_MS - HIDDEN_RECONNECT_JITTER_MS,
    );
    setOnline(true);
    expect(nextReconnectDelay(1, false)).toBeLessThanOrEqual(RECONNECT_BASE_MS);
  });

  it.each(["localhost", "app.localhost", "127.0.0.1", "127.8.0.1", "[::1]"])(
    "keeps the normal ramp for a server on this machine at %s",
    (hostname) => {
      vi.stubGlobal("location", new URL(`http://${hostname}:8000/`));
      setOnline(false);
      expect(nextReconnectDelay(1, false)).toBeLessThanOrEqual(RECONNECT_BASE_MS);
    },
  );

  it.each(["localhost.example", "10.0.0.5", "127.example"])(
    "treats %s as needing the network",
    (hostname) => {
      vi.stubGlobal("location", new URL(`http://${hostname}/`));
      setOnline(false);
      expect(nextReconnectDelay(1, false)).toBeGreaterThan(RECONNECT_MAX_MS);
    },
  );
});

describe("nextReconnectDelay for a socket that never connects", () => {
  afterEach(() => vi.restoreAllMocks());

  it("stretches the cap toward 30 s after a minute of failures, only when asked", () => {
    vi.spyOn(Math, "random").mockReturnValue(1);
    expect(nextReconnectDelay(RECONNECT_STRETCH_AFTER, false, true)).toBe(RECONNECT_MAX_MS);
    expect(nextReconnectDelay(RECONNECT_STRETCH_AFTER + 1, false, true)).toBe(10_000);
    expect(nextReconnectDelay(RECONNECT_STRETCH_AFTER + 2, false, true)).toBe(20_000);
    expect(nextReconnectDelay(RECONNECT_STRETCH_AFTER + 40, false, true)).toBe(
      RECONNECT_STRETCHED_MAX_MS,
    );
    expect(nextReconnectDelay(RECONNECT_STRETCH_AFTER + 40, false)).toBe(RECONNECT_MAX_MS);
  });
});

describe("nextReconnectDelay under a rate limit", () => {
  afterEach(() => {
    resetRateLimitWindowForTests();
    vi.useRealTimers();
  });

  it("waits out the page's rate-limit window, then ramps as before", () => {
    vi.useFakeTimers();
    vi.spyOn(Math, "random").mockReturnValue(0);
    noteRateLimited(20_000);
    expect(nextReconnectDelay(1, false)).toBe(20_000);
    expect(nextReconnectDelay(12, false)).toBe(20_000);
    vi.advanceTimersByTime(20_000);
    expect(nextReconnectDelay(1, false)).toBe(RECONNECT_BASE_MS / 2);
  });
});

describe("awaitReconnectDelay", () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  async function settled(promise: Promise<void>): Promise<boolean> {
    let done = false;
    void promise.then(() => {
      done = true;
    });
    await vi.advanceTimersByTimeAsync(0);
    return done;
  }

  it("ends a hidden wait within a jittered first-retry delay once the page is visible", async () => {
    setPageHidden(true);
    const first = awaitReconnectDelay(1, new AbortController().signal);
    const second = awaitReconnectDelay(1, new AbortController().signal);
    await vi.advanceTimersByTimeAsync(RECONNECT_MAX_MS);
    expect(await settled(first)).toBe(false);

    // A visibility event that leaves the page hidden changes nothing.
    fireVisibilityChange();
    expect(await settled(first)).toBe(false);

    // Waits woken by the same event spread over the visible first-retry window
    // instead of all ending in that tick.
    setPageHidden(false);
    vi.spyOn(Math, "random").mockReturnValueOnce(0).mockReturnValueOnce(0.999);
    fireVisibilityChange();
    expect(await settled(first)).toBe(false);
    await vi.advanceTimersByTimeAsync(RECONNECT_BASE_MS / 2);
    expect(await settled(first)).toBe(true);
    expect(await settled(second)).toBe(false);
    await vi.advanceTimersByTimeAsync(RECONNECT_BASE_MS / 2);
    expect(await settled(second)).toBe(true);
  });

  describe("while offline", () => {
    beforeEach(serveFromRemoteHost);
    afterEach(() => {
      restoreNetwork();
      resetRateLimitWindowForTests();
    });

    it("ends within the first normal delay once the network returns", async () => {
      setOnline(false);
      const wait = awaitReconnectDelay(9, new AbortController().signal);
      await vi.advanceTimersByTimeAsync(RECONNECT_MAX_MS);
      expect(await settled(wait)).toBe(false);
      setOnline(true);
      await vi.advanceTimersByTimeAsync(RECONNECT_BASE_MS);
      expect(await settled(wait)).toBe(true);
    });

    it("needs the page both visible and online", async () => {
      setOnline(false);
      setPageHidden(true);
      const wait = awaitReconnectDelay(1, new AbortController().signal);
      setPageHidden(false);
      fireVisibilityChange();
      await vi.advanceTimersByTimeAsync(RECONNECT_MAX_MS);
      expect(await settled(wait)).toBe(false);
      setOnline(true);
      await vi.advanceTimersByTimeAsync(RECONNECT_BASE_MS);
      expect(await settled(wait)).toBe(true);
    });

    it("still waits out a rate limit after the network returns", async () => {
      setOnline(false);
      const wait = awaitReconnectDelay(1, new AbortController().signal);
      vi.spyOn(Math, "random").mockReturnValue(0);
      noteRateLimited(20_000);
      setOnline(true);
      await vi.advanceTimersByTimeAsync(19_999);
      expect(await settled(wait)).toBe(false);
      await vi.advanceTimersByTimeAsync(1);
      expect(await settled(wait)).toBe(true);
    });
  });

  it("lets a hidden wait run out on its own timer when the page stays hidden", async () => {
    setPageHidden(true);
    const wait = awaitReconnectDelay(1, new AbortController().signal);
    await vi.advanceTimersByTimeAsync(HIDDEN_RECONNECT_MS - HIDDEN_RECONNECT_JITTER_MS - 1);
    expect(await settled(wait)).toBe(false);
    await vi.advanceTimersByTimeAsync(HIDDEN_RECONNECT_JITTER_MS + 1);
    expect(await settled(wait)).toBe(true);
  });

  it("ignores visibility events for a wait scheduled while visible", async () => {
    setPageHidden(false);
    const wait = awaitReconnectDelay(12, new AbortController().signal);
    fireVisibilityChange();
    expect(await settled(wait)).toBe(false);
    await vi.advanceTimersByTimeAsync(RECONNECT_MAX_MS);
    expect(await settled(wait)).toBe(true);
  });

  it("ends immediately on abort, even one that fired before the wait began", async () => {
    setPageHidden(true);
    const live = new AbortController();
    const wait = awaitReconnectDelay(1, live.signal);
    live.abort();
    expect(await settled(wait)).toBe(true);

    const aborted = new AbortController();
    aborted.abort();
    expect(await settled(awaitReconnectDelay(1, aborted.signal))).toBe(true);
  });
});
