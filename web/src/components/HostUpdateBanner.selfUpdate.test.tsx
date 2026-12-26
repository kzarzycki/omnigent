import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import type { Host } from "@/hooks/useHosts";
import { HostUpdateBanner, useOutdatedHost } from "./HostUpdateBanner";

const state = vi.hoisted(() => ({ hosts: [] as Host[] }));

vi.mock("@/hooks/useHosts", () => ({
  useHosts: () => ({ data: state.hosts, refetch: vi.fn() }),
  useUpdateHost: () => ({ mutate: vi.fn(), error: null, isPending: false, reset: vi.fn() }),
}));

function Banner() {
  const { outdated } = useOutdatedHost("laptop");
  return outdated ? <HostUpdateBanner outdated={outdated} onDismiss={() => {}} /> : null;
}

const UPDATING: Host = {
  host_id: "laptop",
  name: "my-laptop",
  owner: "me",
  status: "online",
  update: {
    current: "v1",
    target: "v2",
    command: null,
    can_update: true,
    progress: { state: "updating", message: "", exit_code: null },
  },
};

afterEach(cleanup);

it("keeps showing 'Updating' through the restart of a host that updates itself", () => {
  // No click here: the host started its own update.
  state.hosts = [UPDATING];
  const { rerender } = render(<Banner />);
  expect(screen.getByTestId("host-updating")).toBeTruthy();

  state.hosts = [{ ...UPDATING, status: "offline", update: null }];
  rerender(<Banner />);
  expect(screen.getByTestId("host-updating")).toBeTruthy();

  state.hosts = [{ ...UPDATING, update: null }];
  rerender(<Banner />);
  expect(screen.queryByRole("status")).toBeNull();

  // Back on the target, a later drop is no update.
  state.hosts = [{ ...UPDATING, status: "offline", update: null }];
  rerender(<Banner />);
  expect(screen.queryByRole("status")).toBeNull();
});
