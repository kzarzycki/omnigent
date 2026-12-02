import { act, renderHook } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import {
  DEFAULT_NOTIFICATION_MODE,
  NOTIFICATION_MODE_STORAGE_KEY,
  readNotificationMode,
  useNotificationMode,
  writeNotificationMode,
} from "./notificationPreferences";

afterEach(() => {
  localStorage.removeItem(NOTIFICATION_MODE_STORAGE_KEY);
});

describe("notificationPreferences", () => {
  it("defaults to 'all' when unset or invalid", () => {
    expect(readNotificationMode()).toBe(DEFAULT_NOTIFICATION_MODE);
    expect(readNotificationMode()).toBe("all");
    localStorage.setItem(NOTIFICATION_MODE_STORAGE_KEY, "invalid-mode");
    expect(readNotificationMode()).toBe("all");
  });

  it("persists non-default modes and clears storage for the default", () => {
    writeNotificationMode("questions");
    expect(localStorage.getItem(NOTIFICATION_MODE_STORAGE_KEY)).toBe("questions");
    expect(readNotificationMode()).toBe("questions");

    writeNotificationMode("off");
    expect(localStorage.getItem(NOTIFICATION_MODE_STORAGE_KEY)).toBe("off");
    expect(readNotificationMode()).toBe("off");

    writeNotificationMode("all");
    expect(localStorage.getItem(NOTIFICATION_MODE_STORAGE_KEY)).toBeNull();
    expect(readNotificationMode()).toBe("all");
  });

  it("updates mounted hook readers reactively on write and storage events", () => {
    const { result } = renderHook(() => useNotificationMode());
    expect(result.current).toBe("all");

    act(() => {
      writeNotificationMode("questions");
    });
    expect(result.current).toBe("questions");

    act(() => {
      localStorage.setItem(NOTIFICATION_MODE_STORAGE_KEY, "off");
      window.dispatchEvent(
        new StorageEvent("storage", {
          key: NOTIFICATION_MODE_STORAGE_KEY,
          newValue: "off",
        }),
      );
    });
    expect(result.current).toBe("off");
  });
});
