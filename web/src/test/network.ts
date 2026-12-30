import { vi } from "vitest";

/** Pretend the page came from a remote server, since jsdom's loopback one needs no network. */
export function serveFromRemoteHost(): void {
  vi.stubGlobal("location", new URL("https://omnigent.example/"));
}

/** Set `navigator.onLine` and fire the matching event; restore with {@link restoreNetwork}. */
export function setOnline(online: boolean): void {
  Object.defineProperty(navigator, "onLine", { configurable: true, get: () => online });
  window.dispatchEvent(new Event(online ? "online" : "offline"));
}

export function restoreNetwork(): void {
  Reflect.deleteProperty(navigator, "onLine");
  vi.unstubAllGlobals();
}
