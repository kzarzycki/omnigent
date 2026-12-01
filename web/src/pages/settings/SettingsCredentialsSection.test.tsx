import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { buildCredentialPayload } from "@/hooks/useHarnessCredentials";
import { SettingsCredentialsSection } from "./SettingsCredentialsSection";

const fetchMock = vi.hoisted(() => vi.fn());
vi.mock("@/lib/identity", () => ({ authenticatedFetch: fetchMock }));

const SECRET = "sk-ant-api03-NEVERDISPLAYED";

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status });
}

const REPORT = {
  harnesses: {
    claude: { harness: "claude", connected: true, version: 2, access_expires_at: 1_900_000_000 },
    codex: { harness: "codex", connected: false },
    antigravity: { harness: "antigravity", connected: false },
  },
  api_keys: {
    anthropic: { family: "anthropic", connected: true, key_hint: "…ZZZZ" },
    openai: { family: "openai", connected: false },
    gemini: { family: "gemini", connected: false },
  },
};

function renderSection() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <SettingsCredentialsSection />
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  fetchMock.mockReset();
});
afterEach(cleanup);

describe("SettingsCredentialsSection", () => {
  it("shows enrollment status and expiry without any secret", async () => {
    fetchMock.mockResolvedValue(json(REPORT));
    renderSection();
    const claude = await screen.findByTestId("credential-row-claude");
    expect(within(claude).getByText(/Enrolled/)).toBeTruthy();
    expect(within(claude).getByText(/expires|expired/)).toBeTruthy();
    expect(
      within(screen.getByTestId("credential-row-codex")).getByText("Not enrolled"),
    ).toBeTruthy();
    expect(within(screen.getByTestId("credential-row-anthropic")).getByText(/…ZZZZ/)).toBeTruthy();
    expect(screen.queryByText(SECRET)).toBeNull();
  });

  it("explains when the server has no credential store", async () => {
    fetchMock.mockResolvedValue(json({ detail: "Not Found" }, 404));
    renderSection();
    expect(await screen.findByText(/not enabled on this server/)).toBeTruthy();
  });

  it("enrolls an API key with PUT and never echoes it back", async () => {
    fetchMock.mockImplementation(async (_path: string, init?: RequestInit) =>
      init?.method === "PUT" ? json({ family: "openai", connected: true }) : json(REPORT),
    );
    renderSection();
    const row = await screen.findByTestId("credential-row-openai");
    fireEvent.click(within(row).getByText("Enroll"));
    fireEvent.change(screen.getByLabelText("API key"), { target: { value: SECRET } });
    fireEvent.click(screen.getByText("Save"));
    await waitFor(() => {
      const put = fetchMock.mock.calls.find(([, init]) => init?.method === "PUT");
      expect(put?.[0]).toBe("/v1/credentials/harnesses/openai");
      expect(JSON.parse(put?.[1].body)).toEqual({ payload: { api_key: SECRET } });
    });
    await waitFor(() => expect(screen.queryByLabelText("API key")).toBeNull());
    expect(document.body.textContent).not.toContain(SECRET);
  });

  it("rejects malformed subscription JSON client-side", async () => {
    fetchMock.mockResolvedValue(json(REPORT));
    renderSection();
    const row = await screen.findByTestId("credential-row-codex");
    fireEvent.click(within(row).getByText("Enroll"));
    fireEvent.change(screen.getByLabelText("Credential JSON"), { target: { value: "nope" } });
    fireEvent.click(screen.getByText("Save"));
    expect((await screen.findByRole("alert")).textContent).toMatch(/JSON login file/);
    expect(fetchMock.mock.calls.some(([, init]) => init?.method === "PUT")).toBe(false);
  });

  it("revokes only after confirmation", async () => {
    fetchMock.mockImplementation(async (_path: string, init?: RequestInit) =>
      init?.method === "DELETE" ? json({ revoked: true }) : json(REPORT),
    );
    renderSection();
    const row = await screen.findByTestId("credential-row-claude");
    fireEvent.click(within(row).getByLabelText("Revoke Claude"));
    expect(fetchMock.mock.calls.some(([, init]) => init?.method === "DELETE")).toBe(false);
    fireEvent.click(await screen.findByRole("button", { name: "Revoke" }));
    await waitFor(() => {
      const del = fetchMock.mock.calls.find(([, init]) => init?.method === "DELETE");
      expect(del?.[0]).toBe("/v1/credentials/harnesses/claude");
    });
  });

  it("shows macOS Keychain hint for Claude and Cmd+Shift+. hint for subscription pickers", async () => {
    fetchMock.mockResolvedValue(json(REPORT));
    renderSection();

    const claudeRow = await screen.findByTestId("credential-row-claude");
    fireEvent.click(within(claudeRow).getByText("Replace"));
    expect(
      screen.getByText(
        /security find-generic-password -s "Claude Code-credentials" -a "\$USER" -w/,
      ),
    ).toBeTruthy();
    expect(screen.getByText("omnigent credentials push claude")).toBeTruthy();
    expect(screen.getByText(/on macOS that file holds no tokens/)).toBeTruthy();
    expect(screen.getByText("Cmd+Shift+.")).toBeTruthy();
    expect(screen.getByText("~/.claude")).toBeTruthy();
    expect(screen.getByText("~/.codex")).toBeTruthy();
    expect(screen.getByText("~/.gemini")).toBeTruthy();

    fireEvent.click(screen.getByText("Cancel"));
    const codexRow = screen.getByTestId("credential-row-codex");
    fireEvent.click(within(codexRow).getByText("Enroll"));
    expect(
      screen.queryByText(
        /security find-generic-password -s "Claude Code-credentials" -a "\$USER" -w/,
      ),
    ).toBeNull();
    expect(screen.getByText("Cmd+Shift+.")).toBeTruthy();
  });

  it("caps textarea height with internal scroll when pasting large JSON", async () => {
    fetchMock.mockImplementation(async (_path: string, init?: RequestInit) =>
      init?.method === "PUT" ? json({ harness: "codex", connected: true }) : json(REPORT),
    );
    renderSection();
    const row = await screen.findByTestId("credential-row-codex");
    fireEvent.click(within(row).getByText("Enroll"));

    const textarea = screen.getByLabelText("Credential JSON");
    expect(textarea.className).toContain("max-h-48");
    expect(textarea.className).toContain("overflow-y-auto");
    expect(textarea.className).toContain("field-sizing-fixed");

    const largeJson = JSON.stringify({ tokens: { access_token: "a".repeat(8192) } });
    fireEvent.change(textarea, { target: { value: largeJson } });
    const saveButton = screen.getByRole("button", { name: "Save" });
    expect(saveButton).toBeTruthy();
    fireEvent.click(saveButton);
    await waitFor(() => {
      const put = fetchMock.mock.calls.find(([, init]) => init?.method === "PUT");
      expect(put?.[0]).toBe("/v1/credentials/harnesses/codex");
    });
  });
});

describe("buildCredentialPayload", () => {
  it("parses subscription JSON and wraps API keys", () => {
    expect(buildCredentialPayload("claude", ' {"a": 1} ')).toEqual({ a: 1 });
    expect(buildCredentialPayload("openai", " k ", " https://gw ")).toEqual({
      api_key: "k",
      base_url: "https://gw",
    });
    expect(() => buildCredentialPayload("codex", "[]")).toThrow();
    expect(buildCredentialPayload("claude", " sk-ant-oat01-abc ")).toEqual({
      setup_token: "sk-ant-oat01-abc",
    });
    expect(() => buildCredentialPayload("claude", "sk-ant-oat01-a b")).toThrow();
    // A setup token is claude-only.
    expect(() => buildCredentialPayload("codex", "sk-ant-oat01-abc")).toThrow();
    expect(() => buildCredentialPayload("gemini", "a b")).toThrow();
    expect(() => buildCredentialPayload("gemini", " ")).toThrow();
  });
});
