import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { BACKGROUND_AFTER_MS, backgroundFeed, followPageVisibility } from "./backgroundFeed";
import * as nativeBridge from "./nativeBridge";
import { writeNotificationMode } from "./notificationPreferences";
import * as phonePush from "./phonePush";

type Client = "android" | "ios" | "electron" | "touch browser" | "mouse browser";

function runOn(client: Client): void {
  vi.spyOn(nativeBridge, "isAndroidShell").mockReturnValue(client === "android");
  vi.spyOn(nativeBridge, "isIOSShell").mockReturnValue(client === "ios");
  vi.spyOn(nativeBridge, "isElectronShell").mockReturnValue(client === "electron");
  // A touch-first laptop can run the desktop app, so its pointer must not decide.
  const coarse = client === "touch browser" || client === "electron";
  vi.stubGlobal("matchMedia", (query: string) => ({
    matches: query === "(pointer: coarse)" && coarse,
  }));
}

function setHidden(hidden: boolean): void {
  Object.defineProperty(document, "hidden", { configurable: true, get: () => hidden });
  document.dispatchEvent(new Event("visibilitychange"));
}

beforeEach(() => vi.useFakeTimers());

afterEach(() => {
  Reflect.deleteProperty(document, "hidden");
  writeNotificationMode("all");
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

describe("backgroundFeed", () => {
  it.each([
    ["android", "all", "quiet"],
    ["android", "questions", "quiet"],
    ["android", "off", "closed"],
    ["ios", "all", "quiet"],
    ["touch browser", "all", "closed"],
    ["mouse browser", "off", "full"],
    ["electron", "off", "full"],
  ] as const)("on %s with notifications %s is %s", (client, mode, feed) => {
    runOn(client);
    writeNotificationMode(mode);
    expect(backgroundFeed()).toBe(feed);
  });
});

describe("with push notices", () => {
  it.each([
    ["confirmed", true, "closed"],
    ["not confirmed", false, "quiet"],
  ] as const)("a registration %s leaves the feed right", (_state, active, feed) => {
    runOn("android");
    vi.spyOn(phonePush, "isPhonePushActive").mockReturnValue(active);
    const setBackground = vi.fn();
    const stop = followPageVisibility({ setBackground });
    setHidden(true);
    vi.advanceTimersByTime(BACKGROUND_AFTER_MS - 1);
    expect(setBackground).not.toHaveBeenCalled();
    vi.advanceTimersByTime(1);
    expect(setBackground.mock.calls).toEqual([[feed]]);
    stop();
  });
});

describe("followPageVisibility", () => {
  it("changes the feed only after a while hidden, and restores it at once", () => {
    runOn("android");
    const setBackground = vi.fn();
    const stop = followPageVisibility({ setBackground });

    setHidden(true);
    vi.advanceTimersByTime(BACKGROUND_AFTER_MS - 1);
    setHidden(false);
    vi.advanceTimersByTime(BACKGROUND_AFTER_MS);
    expect(setBackground).not.toHaveBeenCalled();

    setHidden(true);
    vi.advanceTimersByTime(BACKGROUND_AFTER_MS);
    expect(setBackground.mock.calls).toEqual([["quiet"]]);
    setHidden(false);
    expect(setBackground.mock.calls).toEqual([["quiet"], ["full"]]);
    stop();
  });

  it("covers a page that starts hidden, and stops cleanly", () => {
    runOn("touch browser");
    setHidden(true);
    const setBackground = vi.fn();
    const stop = followPageVisibility({ setBackground });
    vi.advanceTimersByTime(BACKGROUND_AFTER_MS);
    expect(setBackground.mock.calls).toEqual([["closed"]]);
    stop();
    expect(setBackground.mock.calls).toEqual([["closed"], ["full"]]);
    setHidden(true);
    vi.advanceTimersByTime(BACKGROUND_AFTER_MS);
    expect(setBackground).toHaveBeenCalledTimes(2);
  });
});
