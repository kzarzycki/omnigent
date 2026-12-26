import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { SandboxStatus } from "@/lib/types";
import type * as PermissionsModule from "@/hooks/usePermissions";
import type * as ChatStoreModule from "@/store/chatStore";
import { handleSessionEvent, useChatStore } from "@/store/chatStore";
import { conversationRegistry } from "@/store/conversationRegistry";
import { FullSessionChat } from "./FullSessionChat";

// The tests seed the session's live state in its registry entry instead of streaming it.
vi.mock("@/store/chatStore", async (importOriginal) => ({
  ...(await importOriginal<typeof ChatStoreModule>()),
  ensureConversationStreamed: vi.fn().mockResolvedValue(undefined),
}));
vi.mock("@/hooks/useSession", async (importOriginal) => ({
  sessionQueryOptions: (await importOriginal<{ sessionQueryOptions: unknown }>())
    .sessionQueryOptions,
  useSession: (id: string | null) => ({
    session: id ? { id, labels: {} } : null,
    isLoading: false,
    error: null,
  }),
}));
vi.mock("@/hooks/usePermissions", async (importOriginal) => ({
  ...(await importOriginal<typeof PermissionsModule>()),
  useCanEdit: () => true,
}));

const SESSION = "c".repeat(32);
const FIRST_MESSAGE = "Help me design the reusable workflow.";
const initialStoreState = useChatStore.getState();

function seedSession({
  sandboxStatus,
  firstMessage = true,
}: {
  sandboxStatus: SandboxStatus | null;
  firstMessage?: boolean;
}) {
  conversationRegistry.acquire(SESSION).setState({
    loadingConversation: false,
    sessionStatus: "idle",
    sandboxStatus,
    // A sandbox create carries the first message, which waits until the sandbox is up.
    pendingUserMessages: firstMessage
      ? [{ tempId: "pending_first", content: [{ type: "input_text", text: FIRST_MESSAGE }] }]
      : [],
  });
}

function renderChat() {
  const queryClient = new QueryClient();
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter>
        <FullSessionChat sessionId={SESSION} />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => conversationRegistry.clear());

afterEach(() => {
  cleanup();
  conversationRegistry.clear();
  useChatStore.setState(initialStoreState);
});

describe("FullSessionChat sandbox launch", () => {
  it("shows its own session's launch, not the open session's", () => {
    const openSessionAsks = "Sign in on your laptop to continue.";
    // The session open on the page is launching too, and waits on the user.
    useChatStore.setState({
      conversationId: "d".repeat(32),
      sandboxStatus: { stage: "action_required", error: null, details: openSessionAsks },
    });
    seedSession({ sandboxStatus: { stage: "cloning", error: null } });
    renderChat();

    expect(screen.getByTestId("runner-starting-indicator")).toHaveTextContent(
      "Cloning repository…",
    );
    expect(screen.queryByText(openSessionAsks)).toBeNull();

    act(() => conversationRegistry.acquire(SESSION).setState({ sandboxStatus: null }));
    expect(screen.queryByTestId("runner-starting-indicator")).toBeNull();
    expect(screen.queryByText(openSessionAsks)).toBeNull();
  });

  it("shows the launch stage below the first message while the sandbox starts", () => {
    seedSession({ sandboxStatus: { stage: "provisioning", error: null } });
    renderChat();

    expect(screen.getByText(FIRST_MESSAGE)).toBeInTheDocument();
    expect(screen.getByTestId("runner-starting-indicator")).toHaveTextContent(
      "Provisioning sandbox…",
    );

    act(() =>
      conversationRegistry
        .acquire(SESSION)
        .setState({ sandboxStatus: { stage: "connecting", error: null } }),
    );
    expect(screen.getByTestId("runner-starting-indicator")).toHaveTextContent("Starting agent…");
  });

  it("shows the launch in place of the empty state before any message", () => {
    seedSession({ sandboxStatus: { stage: "cloning", error: null }, firstMessage: false });
    renderChat();

    expect(screen.getByTestId("runner-starting-indicator")).toHaveTextContent(
      "Cloning repository…",
    );
    expect(screen.queryByText("No messages yet")).toBeNull();
  });

  it.each([
    { name: "below the first message", firstMessage: true },
    { name: "before any message", firstMessage: false },
  ])("shows a failed launch $name", ({ firstMessage }) => {
    seedSession({
      sandboxStatus: { stage: "failed", error: "Spend limit reached" },
      firstMessage,
    });
    renderChat();

    expect(screen.getByTestId("sandbox-failed-indicator")).toHaveTextContent(
      "Sandbox launch failed",
    );
    expect(screen.queryByTestId("runner-starting-indicator")).toBeNull();
  });

  it("says what a launch waiting on the user needs until it's dismissed", () => {
    const details = "Sign in on your laptop to continue.";
    seedSession({ sandboxStatus: { stage: "action_required", error: null, details } });
    renderChat();

    expect(screen.getByTestId("runner-starting-indicator")).toHaveTextContent(
      "Provisioning sandbox…",
    );
    expect(screen.getByText(details)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Dismiss" }));
    expect(screen.queryByText(details)).toBeNull();
    expect(conversationRegistry.peek(SESSION)?.getState().sandboxActionDismissed).toBe(details);
    expect(screen.getByTestId("runner-starting-indicator")).toBeInTheDocument();
  });

  it("shows the launch stage, not Working, while a send waits on the sandbox", () => {
    seedSession({ sandboxStatus: { stage: "provisioning", error: null } });
    // A follow-up from this client, which the server holds until the sandbox is up.
    conversationRegistry.acquire(SESSION).setState({ status: "streaming" });
    renderChat();

    expect(screen.getByTestId("runner-starting-indicator")).toHaveTextContent(
      "Provisioning sandbox…",
    );
    expect(screen.queryByTestId("working-indicator")).toBeNull();

    act(() => conversationRegistry.acquire(SESSION).setState({ sandboxStatus: null }));
    expect(screen.queryByTestId("runner-starting-indicator")).toBeNull();
    expect(screen.getByTestId("working-indicator")).toBeInTheDocument();
  });

  it("shows a failed launch in place of Working", () => {
    seedSession({ sandboxStatus: { stage: "failed", error: "Spend limit reached" } });
    conversationRegistry.acquire(SESSION).setState({ status: "streaming" });
    renderChat();

    expect(screen.getByTestId("sandbox-failed-indicator")).toBeInTheDocument();
    expect(screen.queryByTestId("working-indicator")).toBeNull();
  });

  it("clears the launch state once the sandbox is ready", () => {
    seedSession({ sandboxStatus: { stage: "provisioning", error: null } });
    renderChat();
    expect(screen.getByTestId("runner-starting-indicator")).toBeInTheDocument();

    // A `ready` stage clears the session's launch status.
    act(() => conversationRegistry.acquire(SESSION).setState({ sandboxStatus: null }));

    expect(screen.queryByTestId("runner-starting-indicator")).toBeNull();
    expect(screen.queryByTestId("sandbox-failed-indicator")).toBeNull();
    expect(screen.getByText(FIRST_MESSAGE)).toBeInTheDocument();
  });

  it.each([
    { name: "with a message", firstMessage: true },
    { name: "without messages", firstMessage: false },
  ])("shows no launch state for a session not on a sandbox, $name", ({ firstMessage }) => {
    seedSession({ sandboxStatus: null, firstMessage });
    renderChat();

    expect(screen.queryByTestId("runner-starting-indicator")).toBeNull();
    expect(screen.queryByTestId("sandbox-failed-indicator")).toBeNull();
    if (!firstMessage) expect(screen.getByText("No messages yet")).toBeInTheDocument();
  });
});

describe("FullSessionChat optimistic send continuity", () => {
  it("keeps a sent message continuously visible in the transcript across concurrent turn-end and supervisor arrival", async () => {
    const SENT_TEXT = "Please check the build logs";
    const SUPERVISOR_TEXT = "Status update from coordinator";
    const entry = conversationRegistry.acquire(SESSION);
    entry.setState({
      loadingConversation: false,
      abortController: new AbortController(),
      isNativeTerminalSession: false,
      boundAgentId: "agent_xyz",
      status: "idle",
      sessionStatus: "idle",
      activeResponse: null,
      blocks: [
        {
          type: "text_done",
          fullText: "Finishing previous reply...",
          hasCodeBlocks: false,
          ctx: {
            agent: "agent_xyz",
            depth: 0,
            turn: 1,
            timestamp: 1,
            responseId: "resp_prev",
            itemId: "item_asst_prev",
          },
        },
      ],
      pendingUserMessages: [],
    });

    let resolvePost: (() => void) | undefined;
    const fetchSpy = vi
      .spyOn(globalThis, "fetch")
      .mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === "string" ? input : input.toString();
        if (url === `/v1/sessions/${SESSION}/events` && init?.method === "POST") {
          return new Promise<Response>((resolve) => {
            resolvePost = () =>
              resolve(
                new Response(
                  JSON.stringify({ queued: true, item_id: "ci_ui_1", pending_id: "pend_srv_ui" }),
                  { status: 200, headers: { "Content-Type": "application/json" } },
                ),
              );
          });
        }
        return Promise.resolve(
          new Response(JSON.stringify({}), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          }),
        );
      });

    try {
      renderChat();

      const input = screen.getByTestId("side-chat-input") as HTMLTextAreaElement;
      fireEvent.change(input, { target: { value: SENT_TEXT } });
      fireEvent.click(screen.getByTestId("side-chat-send"));

      // Composer cleared immediately, and the optimistic bubble is visible with zero blank gap.
      expect(input.value).toBe("");
      expect(screen.getByText(SENT_TEXT)).toBeInTheDocument();

      // Previous assistant turn finishes and publishes idle while POST is still in flight.
      act(() => {
        handleSessionEvent(
          {
            type: "session_status",
            conversationId: SESSION,
            status: "idle",
            responseId: "resp_prev",
          },
          SESSION,
        );
      });
      expect(screen.getByText(SENT_TEXT)).toBeInTheDocument();

      // Concurrent supervisor/inter-session message arrives via session.input.consumed.
      act(() => {
        handleSessionEvent(
          {
            type: "session_input_consumed",
            itemId: "item_sup_ui",
            itemType: "message",
            data: {
              role: "user",
              content: [
                { type: "input_text", text: `[Message from session sup_1]\n${SUPERVISOR_TEXT}` },
              ],
            },
            clearedPendingId: null,
          },
          SESSION,
        );
      });
      expect(screen.getByText(SUPERVISOR_TEXT)).toBeInTheDocument();
      expect(screen.getByText(SENT_TEXT)).toBeInTheDocument();

      // POST resolves and a waiting status arrives before server confirms the user input.
      await waitFor(() => expect(resolvePost).toBeDefined());
      await act(async () => {
        resolvePost!();
        await Promise.resolve();
      });
      act(() => {
        handleSessionEvent(
          {
            type: "session_status",
            conversationId: SESSION,
            status: "waiting",
          },
          SESSION,
        );
      });
      expect(screen.getByText(SENT_TEXT)).toBeInTheDocument();

      // Server confirms user input -> cleanly promoted to a single committed bubble.
      act(() => {
        handleSessionEvent(
          {
            type: "session_input_consumed",
            itemId: "item_user_ui",
            itemType: "message",
            data: { role: "user", content: [{ type: "input_text", text: SENT_TEXT }] },
            clearedPendingId: "pend_srv_ui",
          },
          SESSION,
        );
      });
      expect(screen.getAllByText(SENT_TEXT)).toHaveLength(1);
    } finally {
      fetchSpy.mockRestore();
    }
  });
});
