import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { writeHoldNotificationsForBackgroundWork } from "./backgroundWorkNotifications";
import { authenticatedFetch } from "./identity";
import { writeNotificationMode } from "./notificationPreferences";
import {
  checkPhonePush,
  followPhonePush,
  followScreen,
  isPhonePushActive,
  leavePhonePush,
  ON_SCREEN_EVERY_MS,
  PHONE_PUSH_STORAGE_KEY,
  resetPhonePushForTests,
  sendPhonePushTest,
  turnOffPhonePush,
  turnOnPhonePush,
} from "./phonePush";

vi.mock("./identity", () => ({ authenticatedFetch: vi.fn() }));
const fetchMock = vi.mocked(authenticatedFetch);

/** The server's side: what it stores and how it answers. */
let server: { offered: boolean; on: boolean; failure: string | null; down: boolean };

function sent(method: string): unknown[] {
  return fetchMock.mock.calls
    .filter(([, init]) => (init?.method ?? "GET") === method)
    .map(([, init]) => (init?.body ? JSON.parse(String(init.body)) : undefined));
}

function showPage(hidden: boolean): void {
  Object.defineProperty(document, "hidden", { configurable: true, get: () => hidden });
  document.dispatchEvent(new Event("visibilitychange"));
}

function relyOnNotices(): void {
  window.localStorage.setItem(PHONE_PUSH_STORAGE_KEY, "on");
  server.on = true;
}

/** A browser or installed web app: no shell, and a browser's user agent. */
function browseWith(userAgent: string): void {
  vi.stubGlobal("omnigentNative", undefined);
  vi.spyOn(window.navigator, "userAgent", "get").mockReturnValue(userAgent);
}

const ANDROID_CHROME =
  "Mozilla/5.0 (Linux; Android 16; Pixel 9) AppleWebKit/537.36 Chrome/143.0 Mobile Safari/537.36";

const settled = () => vi.waitFor(() => expect(sent("GET").length).toBeGreaterThan(0));

beforeEach(() => {
  server = { offered: true, on: false, failure: null, down: false };
  vi.stubGlobal("omnigentNative", { kind: "android" });
  fetchMock.mockImplementation((_url, init) => {
    if (server.down) return Promise.reject(new TypeError("Failed to fetch"));
    if (!server.offered) return Promise.resolve(new Response(null, { status: 404 }));
    if (init?.method === "PUT") server.on = true;
    if (init?.method === "DELETE") server.on = false;
    return Promise.resolve(
      init?.method
        ? new Response(null, { status: 204 })
        : Response.json({
            on: server.on,
            topic_link: "ntfy://ntfy.example/t",
            failure: server.failure,
          }),
    );
  });
});

afterEach(() => {
  window.localStorage.removeItem(PHONE_PUSH_STORAGE_KEY);
  resetPhonePushForTests();
  writeNotificationMode("all");
  writeHoldNotificationsForBackgroundWork(false);
  Reflect.deleteProperty(document, "hidden");
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  fetchMock.mockReset();
});

describe("turning notices on and off", () => {
  it("relies on the server only once it has this phone's settings", async () => {
    await checkPhonePush();
    expect(isPhonePushActive()).toBe(false);

    server.down = true;
    expect(await turnOnPhonePush()).toBe(false);
    expect(isPhonePushActive()).toBe(false);

    server.down = false;
    expect(await turnOnPhonePush()).toBe(true);
    expect(isPhonePushActive()).toBe(true);
    expect(sent("PUT").at(-1)).toEqual({
      filter: "all",
      hold_for_background_work: false,
      app_origin: window.location.origin,
      link: "app",
    });
  });

  it("is offered in a browser on Android, whose notices open the browser", async () => {
    browseWith(ANDROID_CHROME);
    const stop = followPhonePush(vi.fn());
    await settled();
    expect(await turnOnPhonePush()).toBe(true);
    expect(isPhonePushActive()).toBe(true);
    expect(sent("PUT").at(-1)).toMatchObject({ link: "web" });
    stop();
  });

  it("stays on when the server can't be told to stop", async () => {
    relyOnNotices();
    server.down = true;
    expect(await turnOffPhonePush()).toBe(false);
    expect(isPhonePushActive()).toBe(true);

    server.down = false;
    expect(await turnOffPhonePush()).toBe(true);
    expect(isPhonePushActive()).toBe(false);
    expect(server.on).toBe(false);
  });

  it("turns off on sign-out, on this phone even when the server is out of reach", async () => {
    await leavePhonePush();
    expect(fetchMock).not.toHaveBeenCalled();

    relyOnNotices();
    await leavePhonePush();
    expect(server.on).toBe(false);

    relyOnNotices();
    server.down = true;
    await leavePhonePush();
    expect(window.localStorage.getItem(PHONE_PUSH_STORAGE_KEY)).toBeNull();
  });
});

describe("sendPhonePushTest", () => {
  const answerWith = (accepted: boolean, ...levels: (number | null)[]) =>
    fetchMock.mockImplementation((url) =>
      Promise.resolve(
        Response.json(
          String(url).startsWith("/v1/sessions")
            ? { data: levels.map((level, n) => ({ id: `s${n}`, permission_level: level })) }
            : { accepted, on: false, topic_link: null, failure: null },
        ),
      ),
    );

  it.each([
    [true, "accepted"],
    [false, "refused"],
  ] as const)("opens the user's newest own session (accepted=%s)", async (accepted, result) => {
    answerWith(accepted, 1, null, null);
    expect(await sendPhonePushTest()).toBe(result);
    expect(sent("POST")).toEqual([
      { session_id: "s1", app_origin: window.location.origin, link: "app" },
    ]);
  });

  it("opens the browser when tested from one", async () => {
    browseWith(ANDROID_CHROME);
    answerWith(true, null);
    expect(await sendPhonePushTest()).toBe("accepted");
    expect(sent("POST")).toMatchObject([{ link: "web" }]);
  });

  it("sends nothing without a session of the user's own", async () => {
    answerWith(true, 1);
    expect(await sendPhonePushTest()).toBe("no session");
    expect(sent("POST")).toEqual([]);
  });
});

describe("followPhonePush", () => {
  it("does nothing off Android", () => {
    vi.stubGlobal("omnigentNative", { kind: "ios" });
    followPhonePush(vi.fn())();
    for (const agent of ["iPhone; CPU iPhone OS 19_0", "X11; Linux x86_64"]) {
      browseWith(`Mozilla/5.0 (${agent})`);
      followPhonePush(vi.fn())();
    }
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it.each([
    ["ntfy refused the last notice", () => (server.failure = "HTTP 403")],
    ["another phone turned them off", () => (server.on = false)],
    ["the server no longer offers them", () => (server.offered = false)],
  ])("takes over with one warning when %s, until they work again", async (_name, breakIt) => {
    relyOnNotices();
    const onTrouble = vi.fn();
    const stop = followPhonePush(onTrouble);
    expect(isPhonePushActive()).toBe(true);
    await settled();
    breakIt();
    showPage(false);
    await vi.waitFor(() => expect(isPhonePushActive()).toBe(false));
    showPage(false);
    await vi.waitFor(() => expect(sent("GET")).toHaveLength(3));
    expect(onTrouble).toHaveBeenCalledOnce();

    server = { offered: true, on: true, failure: null, down: false };
    showPage(false);
    await vi.waitFor(() => expect(isPhonePushActive()).toBe(true));
    stop();
  });

  it("goes by the newest answer when an older one arrives late", async () => {
    relyOnNotices();
    let answerLate = (_response: Response): void => {};
    fetchMock.mockReturnValueOnce(
      new Promise((resolve) => {
        answerLate = resolve;
      }),
    );
    const first = checkPhonePush();
    server.on = false;
    await checkPhonePush();
    answerLate(Response.json({ on: true, topic_link: null, failure: null }));
    await first;
    expect(isPhonePushActive()).toBe(false);
  });

  it("changes nothing while the server can't be asked", async () => {
    relyOnNotices();
    server.down = true;
    await checkPhonePush();
    expect(isPhonePushActive()).toBe(true);
  });

  it("sends a changed filter or hold, and an unchanged one only once", async () => {
    relyOnNotices();
    const stop = followPhonePush(vi.fn());
    await vi.waitFor(() => expect(sent("PUT")).toHaveLength(1));
    showPage(false);
    await vi.waitFor(() => expect(sent("GET")).toHaveLength(2));
    writeNotificationMode("questions");
    writeHoldNotificationsForBackgroundWork(true);
    await vi.waitFor(() =>
      expect(sent("PUT").at(-1)).toMatchObject({
        filter: "questions",
        hold_for_background_work: true,
      }),
    );
    expect(sent("PUT")).toHaveLength(3);
    stop();
    writeNotificationMode("off");
    expect(sent("PUT")).toHaveLength(3);
  });
});

describe("followScreen", () => {
  it("names the open session while it is on screen, and on every new connection", () => {
    vi.useFakeTimers();
    let reconnect = () => {};
    const showOnScreen = vi.fn();
    const stop = followScreen("a", {
      showOnScreen,
      subscribeStatus: (listener) => {
        reconnect = listener;
        return () => {};
      },
    });
    vi.advanceTimersByTime(ON_SCREEN_EVERY_MS);
    reconnect();
    expect(showOnScreen.mock.calls).toEqual([["a"], ["a"], ["a"]]);

    showOnScreen.mockClear();
    showPage(true);
    vi.advanceTimersByTime(3 * ON_SCREEN_EVERY_MS);
    expect(showOnScreen.mock.calls).toEqual([[null]]);
    showPage(false);
    expect(showOnScreen).toHaveBeenLastCalledWith("a");
    stop();
    expect(showOnScreen).toHaveBeenLastCalledWith(null);
    showOnScreen.mockClear();
    vi.advanceTimersByTime(ON_SCREEN_EVERY_MS);
    expect(showOnScreen).not.toHaveBeenCalled();
  });
});
