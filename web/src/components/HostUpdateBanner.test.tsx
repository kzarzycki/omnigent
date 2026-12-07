import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Host, HostUpdate } from "@/hooks/useHosts";
import { HostUpdateBanner, useOutdatedHost } from "./HostUpdateBanner";

const state = vi.hoisted(() => ({
  hosts: [] as Host[],
  mutate: vi.fn(),
  error: null as Error | null,
  pending: false,
  reset: vi.fn(),
  fastPollCalls: [] as boolean[],
}));

vi.mock("@/hooks/useHosts", () => ({
  useHosts: (options: { enabled?: boolean; fastPoll?: boolean } = {}) => {
    if (options.fastPoll) state.fastPollCalls.push(options.enabled ?? true);
    return { data: state.hosts, refetch: vi.fn() };
  },
  useUpdateHost: () => ({
    mutate: state.mutate,
    error: state.error,
    isPending: state.pending,
    reset: state.reset,
  }),
}));
vi.mock("@/lib/clipboard", () => ({ copyText: vi.fn() }));

function host(overrides: Partial<Host> = {}): Host {
  return {
    host_id: "laptop",
    name: "zarz-mbp",
    owner: "me",
    status: "online",
    update: { current: "1a2b3c4d5", target: "c25ddceb8", command: "update-host.sh" },
    ...overrides,
  };
}

function Banner({ hostId = "laptop" }: { hostId?: string }) {
  const { outdated, dismissToday, startUpdate, updateError, updatePending } =
    useOutdatedHost(hostId);
  return outdated ? (
    <HostUpdateBanner
      outdated={outdated}
      onDismiss={() => dismissToday(outdated)}
      onUpdate={() => startUpdate(outdated)}
      updateError={updateError}
      updatePending={updatePending}
    />
  ) : null;
}

function updatable(progress: HostUpdate["progress"] = null, overrides: Partial<Host> = {}): Host {
  return host({
    update: {
      current: "1a2b3c4d5",
      target: "c25ddceb8",
      command: "update-host.sh",
      can_update: true,
      progress,
    },
    ...overrides,
  });
}

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date(2026, 9, 27, 10, 0));
  localStorage.clear();
  state.hosts = [host()];
  state.mutate.mockReset();
  state.error = null;
  state.pending = false;
  state.reset.mockReset();
  state.fastPollCalls = [];
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe("HostUpdateBanner", () => {
  it("names the machine, both builds and the server's update command", () => {
    render(<Banner />);
    expect(screen.getByText("Omnigent c25ddceb8 is available for zarz-mbp.")).toBeTruthy();
    expect(screen.getByText(/It runs 1a2b3c4d5/)).toBeTruthy();
    expect(screen.getByRole("button", { name: "Copy update-host.sh" })).toBeTruthy();
  });

  it("names builds by release version when the server sends labels", () => {
    state.hosts = [
      host({
        update: {
          current: "1a2b3c4d5",
          target: "c25ddceb8",
          current_label: "v0.24.0-mine.79",
          target_label: "v0.24.0-mine.80",
          command: "update-host.sh",
        },
      }),
    ];
    render(<Banner />);
    expect(screen.getByText("Omnigent v0.24.0-mine.80 is available for zarz-mbp.")).toBeTruthy();
    expect(screen.getByText(/It runs v0\.24\.0-mine\.79/)).toBeTruthy();
  });

  it("says from when the update is required, before the date", () => {
    state.hosts = [
      host({
        update: {
          current: "0.19.0",
          target: "0.20.0",
          command: "update-host.sh",
          minimum: "0.20.0",
          required_from: "2026-12-15T00:00:00+00:00",
          required: false,
        },
      }),
    ];
    render(<Banner />);
    expect(screen.getByText(/zarz-mbp must update by .*2026/)).toBeTruthy();
    expect(screen.getByText(/new sessions need 0\.20\.0 or newer/)).toBeTruthy();
    expect(screen.getByRole("button", { name: "Copy update-host.sh" })).toBeTruthy();
  });

  it("says new sessions are refused once the minimum is enforced", () => {
    state.hosts = [
      host({
        update: {
          current: "0.19.0",
          target: "0.20.0",
          command: "update-host.sh",
          minimum: "0.20.0",
          required_from: null,
          required: true,
        },
      }),
    ];
    render(<Banner />);
    expect(screen.getByText("zarz-mbp must update to start new sessions.")).toBeTruthy();
    expect(screen.getByText(/Running sessions are not affected/)).toBeTruthy();
  });

  it("shows no command when the deploy sets none", () => {
    state.hosts = [host({ update: { current: "1a2b3c4d5", target: "c25ddceb8", command: null } })];
    render(<Banner />);
    expect(screen.getByText(/Update zarz-mbp to get the latest fixes/)).toBeTruthy();
    expect(screen.queryByRole("button", { name: /^Copy / })).toBeNull();
  });

  it("lists what changed, grouped into features and fixes with counts", () => {
    state.hosts = [
      host({
        update: {
          current: "1a2b3c4d5",
          target: "c25ddceb8",
          command: "update-host.sh",
          changes: { features: ["web: add x (#1)", "y (#2)"], fixes: ["z (#3)"] },
        },
      }),
    ];
    render(<Banner />);
    expect(screen.getByText("(2 features, 1 fix)")).toBeTruthy();
    expect(screen.getByText("Features (2)")).toBeTruthy();
    expect(screen.getByText("Fixes (1)")).toBeTruthy();
    expect(screen.getByText("web: add x (#1)")).toBeTruthy();
    expect(screen.getByText("z (#3)")).toBeTruthy();
  });

  it.each([
    ["absent", undefined],
    ["null", null],
    ["empty", { features: [], fixes: [] }],
  ])("shows no What's new section when the list is %s", (_label, changes) => {
    state.hosts = [
      host({ update: { current: "1a2b3c4d5", target: "c25ddceb8", command: "x", changes } }),
    ];
    render(<Banner />);
    expect(screen.queryByText(/What's new/)).toBeNull();
    expect(screen.getByRole("status")).toBeTruthy();
  });

  it.each([
    ["is current", host({ update: null })],
    ["is offline", host({ status: "offline" })],
    ["is another host", host({ host_id: "other" })],
  ])("stays hidden when the session's host %s", (_label, listed) => {
    state.hosts = [listed];
    render(<Banner />);
    expect(screen.queryByRole("status")).toBeNull();
  });

  it("'Not now' hides it for the day and for that target only", () => {
    const { rerender } = render(<Banner />);
    fireEvent.click(screen.getByRole("button", { name: "Not now" }));
    expect(screen.queryByRole("status")).toBeNull();

    state.hosts = [host({ update: { current: "1a2b3c4d5", target: "d00dfeed1", command: "x" } })];
    rerender(<Banner />);
    expect(screen.getByText("Omnigent d00dfeed1 is available for zarz-mbp.")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Not now" }));
    vi.setSystemTime(new Date(2026, 9, 28, 10, 0));
    rerender(<Banner />);
    expect(screen.getByRole("status")).toBeTruthy();
  });

  it("offers no button on a host without a configured updater, only the command", () => {
    render(<Banner />);
    expect(screen.queryByRole("button", { name: /Update now/ })).toBeNull();
    expect(screen.getByRole("button", { name: "Copy update-host.sh" })).toBeTruthy();
  });

  it("offers 'Update now' on a host that can update itself, and a click asks for it", () => {
    state.hosts = [updatable()];
    render(<Banner />);
    fireEvent.click(screen.getByRole("button", { name: "Update now" }));
    expect(state.mutate).toHaveBeenCalledTimes(1);
  });

  it("shows 'Updating' in place, without the button, while the updater runs", () => {
    state.hosts = [updatable({ state: "updating", message: "", exit_code: null })];
    render(<Banner />);
    expect(screen.getByTestId("host-updating").textContent).toContain("Updating zarz-mbp");
    expect(screen.queryByRole("button", { name: "Update now" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Not now" })).toBeNull();
    // It polls the host list closely only while an update runs.
    expect(state.fastPollCalls).toContain(true);
  });

  it("does not poll closely when no update runs", () => {
    state.hosts = [updatable()];
    render(<Banner />);
    expect(state.fastPollCalls.every((enabled) => enabled === false)).toBe(true);
  });

  it("shows the updater's message when it ended without updating, with a retry", () => {
    state.hosts = [
      updatable({ state: "finished", message: "deferred: a session is mid-turn", exit_code: 0 }),
    ];
    render(<Banner />);
    expect(screen.getByText("zarz-mbp did not update.")).toBeTruthy();
    expect(screen.getByText("deferred: a session is mid-turn")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Try again" })).toBeTruthy();
  });

  it.each([
    [true, "Running sessions keep going through the restart."],
    [false, "Restarting stops running sessions mid-turn; they resume on your next message."],
  ])("tells whether a restart keeps running sessions (keeps_runners %s)", (keeps, line) => {
    state.hosts = [updatable()];
    state.hosts[0].update!.keeps_runners = keeps;
    render(<Banner />);
    expect(screen.getByTestId("host-update-keeps-runners").textContent).toBe(line);
    expect(screen.getByRole("button", { name: "Update now" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Not now" })).toBeTruthy();
  });

  it("shows no restart line on a host without a configured updater", () => {
    render(<Banner />);
    expect(screen.queryByTestId("host-update-keeps-runners")).toBeNull();
  });

  it("keeps the command behind 'Or run it by hand' on a host that updates itself", () => {
    state.hosts = [updatable()];
    render(<Banner />);
    expect(screen.queryByRole("button", { name: "Copy update-host.sh" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Or run it by hand" })).toBeNull();
  });

  it("after a failure shows the last lines, 'Try again' and a by-hand link for the command", () => {
    state.hosts = [
      updatable({ state: "failed", message: "line 1\nsignature check failed", exit_code: 3 }),
    ];
    render(<Banner />);
    expect(screen.getByText(/signature check failed/)).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Copy update-host.sh" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(state.mutate).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole("button", { name: "Or run it by hand" }));
    expect(screen.getByRole("button", { name: "Copy update-host.sh" })).toBeTruthy();
    // The link gives way to the command it revealed.
    expect(screen.queryByRole("button", { name: "Or run it by hand" })).toBeNull();
  });

  it("offers the by-hand link when the updater ended without updating", () => {
    state.hosts = [updatable({ state: "finished", message: "deferred", exit_code: 0 })];
    render(<Banner />);
    fireEvent.click(screen.getByRole("button", { name: "Or run it by hand" }));
    expect(screen.getByRole("button", { name: "Copy update-host.sh" })).toBeTruthy();
  });

  it("starts each host's by-hand reveal hidden, and again on 'Try again'", () => {
    const failed = { state: "failed", message: "boom", exit_code: 1 } as const;
    state.hosts = [updatable(failed), updatable(failed, { host_id: "other", name: "other-mbp" })];
    const { rerender } = render(<Banner hostId="laptop" />);
    fireEvent.click(screen.getByRole("button", { name: "Or run it by hand" }));
    rerender(<Banner hostId="other" />);
    expect(screen.queryByRole("button", { name: "Copy update-host.sh" })).toBeNull();
    expect(screen.getByRole("button", { name: "Or run it by hand" })).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Or run it by hand" }));
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(screen.queryByRole("button", { name: "Copy update-host.sh" })).toBeNull();
    expect(screen.getByRole("button", { name: "Or run it by hand" })).toBeTruthy();
  });

  it("drops the restart line while the update runs", () => {
    state.hosts = [updatable({ state: "updating", message: "", exit_code: null })];
    render(<Banner />);
    expect(screen.queryByTestId("host-update-keeps-runners")).toBeNull();
  });

  it("does not point a self-updating host at its command in the copy", () => {
    state.hosts = [updatable()];
    render(<Banner />);
    expect(screen.getByText(/Update zarz-mbp to get the latest fixes\.$/)).toBeTruthy();
    expect(screen.queryByText(/Running sessions finish first/)).toBeNull();
  });

  it.each([
    ["enforced", { minimum: "0.20.0", required_from: null, required: true }],
    [
      "upcoming",
      { minimum: "0.20.0", required_from: "2026-12-15T00:00:00+00:00", required: false },
    ],
  ])(
    "leaves the restart line to say what happens to sessions when the minimum is %s",
    (_l, minimum) => {
      state.hosts = [updatable()];
      state.hosts[0].update = { ...state.hosts[0].update!, ...minimum };
      render(<Banner />);
      expect(
        screen.queryByText(/Running sessions (are not affected|will keep running)/),
      ).toBeNull();
      expect(screen.getByTestId("host-update-keeps-runners")).toBeTruthy();
    },
  );

  it("shows a failing updater's error and exit status", () => {
    state.hosts = [updatable({ state: "failed", message: "signature check failed", exit_code: 3 })];
    render(<Banner />);
    expect(screen.getByText("Updating zarz-mbp failed (exit status 3).")).toBeTruthy();
    expect(screen.getByText("signature check failed")).toBeTruthy();
  });

  it("shows why the host refused a click", () => {
    state.hosts = [updatable()];
    state.error = new Error("not your host");
    render(<Banner />);
    expect(screen.getByRole("alert").textContent).toBe("not your host");
  });

  it("disables 'Update now' while the click's request is in flight", () => {
    state.hosts = [updatable()];
    state.pending = true;
    render(<Banner />);
    expect((screen.getByRole("button", { name: "Update now" }) as HTMLButtonElement).disabled).toBe(
      true,
    );
  });

  it("hides a stale refusal once the update is running", () => {
    state.hosts = [updatable({ state: "updating", message: "", exit_code: null })];
    state.error = new Error("not your host");
    render(<Banner />);
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("forgets the last refusal when the session's host changes", () => {
    state.hosts = [updatable()];
    const { rerender } = render(<Banner hostId="laptop" />);
    state.reset.mockClear();
    state.hosts = [updatable(null, { host_id: "other" })];
    rerender(<Banner hostId="other" />);
    expect(state.reset).toHaveBeenCalled();
  });

  it("keeps showing 'Updating' while the host restarts, then goes when it is back on target", () => {
    state.hosts = [updatable()];
    const { rerender } = render(<Banner />);
    fireEvent.click(screen.getByRole("button", { name: "Update now" }));
    state.mutate.mock.calls[0][1].onSuccess();

    state.hosts = [updatable(null, { status: "offline", update: null })];
    rerender(<Banner />);
    expect(screen.getByTestId("host-updating")).toBeTruthy();

    state.hosts = [host({ update: null })];
    rerender(<Banner />);
    expect(screen.queryByRole("status")).toBeNull();
  });
});
