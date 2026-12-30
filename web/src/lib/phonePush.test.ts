import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { writeHoldNotificationsForBackgroundWork } from "./backgroundWorkNotifications";
import { authenticatedFetch } from "./identity";
import { writeNotificationMode } from "./notificationPreferences";
import {
  followPhonePush,
  INSTALLATION_STORAGE_KEY,
  isPhonePushActive,
  leavePhonePush,
  resetPhonePushForTests,
} from "./phonePush";

vi.mock("./identity", () => ({ authenticatedFetch: vi.fn() }));
const fetchMock = vi.mocked(authenticatedFetch);

/** A phone shell whose token the test can change. */
class FakeShell {
  token: string | null = "token-a";
  deleted = 0;
  private listeners = new Set<() => void>();

  readonly api = {
    kind: "android",
    getPushToken: () => Promise.resolve(this.token),
    onPushTokenChanged: (callback: () => void) => {
      this.listeners.add(callback);
      return () => this.listeners.delete(callback);
    },
    deletePushToken: () => {
      this.deleted += 1;
    },
  };

  changeToken(token: string): void {
    this.token = token;
    for (const listener of this.listeners) listener();
  }
}

let shell: FakeShell;
let stop: () => void;

function follow(available = true): void {
  stop = followPhonePush(available);
}

function answer(...statuses: number[]): void {
  for (const status of statuses) {
    fetchMock.mockResolvedValueOnce(new Response(null, { status }));
  }
}

function sent(): { method?: string; id: string; body: unknown }[] {
  return fetchMock.mock.calls.map(([url, init]) => ({
    method: init?.method,
    id: String(url).replace("/v1/push/devices/", ""),
    body: init?.body ? JSON.parse(String(init.body)) : undefined,
  }));
}

/** Let started requests run on. */
async function settled(): Promise<void> {
  await new Promise<void>((resolve) => {
    setTimeout(resolve, 0);
  });
}

function showPage(hidden: boolean): void {
  Object.defineProperty(document, "hidden", { configurable: true, get: () => hidden });
  document.dispatchEvent(new Event("visibilitychange"));
}

beforeEach(() => {
  shell = new FakeShell();
  stop = () => {};
  vi.stubGlobal("omnigentNative", shell.api);
  fetchMock.mockImplementation(() => Promise.resolve(new Response(null, { status: 204 })));
});

afterEach(() => {
  stop();
  resetPhonePushForTests();
  writeNotificationMode("all");
  writeHoldNotificationsForBackgroundWork(false);
  window.localStorage.removeItem(INSTALLATION_STORAGE_KEY);
  Reflect.deleteProperty(document, "hidden");
  vi.unstubAllGlobals();
  fetchMock.mockReset();
});

describe("followPhonePush", () => {
  it("registers the phone, and is active only once the server confirms", async () => {
    let confirm = (_response: Response): void => {};
    fetchMock.mockReturnValueOnce(
      new Promise((resolve) => {
        confirm = resolve;
      }),
    );
    follow();
    await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledOnce());
    expect(isPhonePushActive()).toBe(false);

    confirm(new Response(null, { status: 204 }));
    await vi.waitFor(() => expect(isPhonePushActive()).toBe(true));
    const [request] = sent();
    expect(request.method).toBe("PUT");
    expect(request.id).toBe(window.localStorage.getItem(INSTALLATION_STORAGE_KEY));
    expect(request.body).toEqual({
      platform: "android",
      token: "token-a",
      filter: "all",
      hold_for_background_work: false,
    });
  });

  it("registers again when the token, the filter or the hold changes", async () => {
    follow();
    await vi.waitFor(() => expect(isPhonePushActive()).toBe(true));
    shell.changeToken("token-b");
    await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
    writeNotificationMode("questions");
    await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(3));
    writeHoldNotificationsForBackgroundWork(true);
    await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(4));

    expect(new Set(sent().map((request) => request.id)).size).toBe(1);
    expect(sent().at(-1)?.body).toEqual({
      platform: "android",
      token: "token-b",
      filter: "questions",
      hold_for_background_work: true,
    });
    // The same token again is no news.
    shell.changeToken("token-b");
    await settled();
    expect(fetchMock).toHaveBeenCalledTimes(4);
  });

  it("stays off when registering fails, and tries again when the page is shown", async () => {
    answer(503);
    follow();
    await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledOnce());
    showPage(true);
    expect(isPhonePushActive()).toBe(false);
    expect(fetchMock).toHaveBeenCalledOnce();

    showPage(false);
    await vi.waitFor(() => expect(isPhonePushActive()).toBe(true));
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("takes a new installation id when the last user of this phone holds the old one", async () => {
    window.localStorage.setItem(INSTALLATION_STORAGE_KEY, "old-id");
    answer(409, 204);
    follow();
    await vi.waitFor(() => expect(isPhonePushActive()).toBe(true));
    const ids = sent().map((request) => request.id);
    expect(ids[0]).toBe("old-id");
    expect(ids[1]).not.toBe("old-id");
    expect(window.localStorage.getItem(INSTALLATION_STORAGE_KEY)).toBe(ids[1]);
  });

  it.each([
    ["the server has no push", () => follow(false)],
    [
      "the shell predates push",
      () => {
        vi.stubGlobal("omnigentNative", { kind: "android" });
        follow();
      },
    ],
    [
      "the shell was built without push",
      () => {
        shell.token = null;
        follow();
      },
    ],
  ])("registers nothing when %s", async (_why, start) => {
    start();
    await settled();
    expect(fetchMock).not.toHaveBeenCalled();
    expect(isPhonePushActive()).toBe(false);
  });
});

describe("leavePhonePush", () => {
  it("forgets the phone on the server and in the shell, and doesn't register it again", async () => {
    follow();
    await vi.waitFor(() => expect(isPhonePushActive()).toBe(true));
    const left = leavePhonePush();
    // The shell reports the replacement token while the page is still up.
    shell.changeToken("token-b");
    await left;

    expect(shell.deleted).toBe(1);
    expect(isPhonePushActive()).toBe(false);
    expect(sent().map((request) => request.method)).toEqual(["PUT", "DELETE"]);
    expect(sent()[1].id).toBe(sent()[0].id);
  });

  it("lets signing out go ahead when the server can't be reached", async () => {
    follow();
    await vi.waitFor(() => expect(isPhonePushActive()).toBe(true));
    fetchMock.mockRejectedValueOnce(new Error("offline"));
    await expect(leavePhonePush()).resolves.toBeUndefined();
    expect(shell.deleted).toBe(1);
  });
});
