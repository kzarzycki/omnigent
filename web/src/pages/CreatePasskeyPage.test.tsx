import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type * as WebAuthn from "@/lib/webauthn";
import { passkeyTabLink } from "@/lib/passkeyTab";
import { CreatePasskeyPage } from "./CreatePasskeyPage";

const mockCreate = vi.hoisted(() => vi.fn());
vi.mock("@/lib/webauthn", async (importOriginal) => ({
  ...(await importOriginal<typeof WebAuthn>()),
  createPasskeyCredential: mockCreate,
}));
vi.mock("@/lib/branding", () => ({ useAppName: () => "Omnigent" }));
vi.mock("@/pages/onboarding/AuthCardShell", () => ({
  AuthCardShell: ({ children }: { children: React.ReactNode }) => <main>{children}</main>,
}));

const OPTIONS = {
  rp: { id: "example.test", name: "Omnigent" },
  user: { id: "dXNlcg", name: "alice", displayName: "Alice" },
  challenge: "Y2hhbGw",
  pubKeyCredParams: [],
};
const CREDENTIAL = {
  id: "bmV3",
  rawId: "bmV3",
  type: "public-key",
  response: { clientDataJSON: "e30", attestationObject: "o2M" },
};
const HASH = `#state=s1&options=${Buffer.from(JSON.stringify(OPTIONS)).toString("base64url")}`;

function open(hash: string) {
  // jsdom can't navigate; the page's own assignment is observed on this stand-in.
  vi.stubGlobal("location", { href: "http://localhost/create-passkey", hash });
  render(<CreatePasskeyPage />);
}

describe("CreatePasskeyPage", () => {
  beforeEach(() => {
    mockCreate.mockReset();
  });
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it("creates the passkey only on a tap, then follows the app's link with it", async () => {
    mockCreate.mockResolvedValue(CREDENTIAL);
    open(HASH);
    expect(screen.getByText("alice")).toBeTruthy();
    expect(mockCreate).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "Create passkey" }));

    const link = await screen.findByRole("link", { name: "Open the app" });
    expect(mockCreate).toHaveBeenCalledExactlyOnceWith(OPTIONS);
    expect(link.getAttribute("href")).toBe(passkeyTabLink("s1", CREDENTIAL));
    expect(window.location.href).toBe(passkeyTabLink("s1", CREDENTIAL));
  });

  it("stays here for another try when the passkey isn't created", async () => {
    mockCreate.mockRejectedValue(Object.assign(new Error("x"), { name: "NotAllowedError" }));
    open(HASH);
    fireEvent.click(screen.getByRole("button", { name: "Create passkey" }));

    expect((await screen.findByRole("alert")).textContent).toMatch(/cancelled or timed out/);
    const retry = screen.getByRole<HTMLButtonElement>("button", { name: "Create passkey" });
    await waitFor(() => expect(retry.disabled).toBe(false));
    expect(window.location.href).toBe("http://localhost/create-passkey");
  });

  it("offers nothing on a damaged link", () => {
    open("#state=s1");
    expect(screen.getByRole("alert").textContent).toMatch(/incomplete/);
    expect(screen.queryByRole("button")).toBeNull();
  });
});
