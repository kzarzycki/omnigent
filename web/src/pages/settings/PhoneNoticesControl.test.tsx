import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter } from "react-router-dom";

import * as phonePush from "@/lib/phonePush";
import { PhoneNoticesControl } from "./PhoneNoticesControl";

function show(state: phonePush.PhonePushState, link: "app" | "web" = "app"): void {
  vi.spyOn(phonePush, "phoneLink").mockReturnValue(link);
  vi.spyOn(phonePush, "usePhonePush").mockReturnValue({
    state,
    topicLink: "ntfy://ntfy.example/omnigent",
  });
  render(<PhoneNoticesControl />, { wrapper: MemoryRouter });
}

const button = (name: string) => screen.getByRole("button", { name });
const turnOn = vi.fn<() => Promise<boolean>>();
const sendTest = vi.fn<() => Promise<phonePush.PhonePushTest>>();

beforeEach(() => {
  turnOn.mockResolvedValue(true);
  sendTest.mockResolvedValue("accepted");
  vi.spyOn(phonePush, "turnOnPhonePush").mockImplementation(turnOn);
  vi.spyOn(phonePush, "sendPhonePushTest").mockImplementation(sendTest);
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  turnOn.mockReset();
  sendTest.mockReset();
});

describe("PhoneNoticesControl", () => {
  it("shows nothing where the server can't notify this phone", () => {
    show("unavailable");
    expect(document.body).toHaveTextContent("");
  });

  it("turns on only after a test notice was accepted and the user says it arrived", async () => {
    show("off");
    fireEvent.click(screen.getByRole("switch"));
    expect(screen.getByRole("link", { name: "Open the topic in ntfy" })).toHaveAttribute(
      "href",
      "ntfy://ntfy.example/omnigent",
    );
    expect(screen.queryByRole("button", { name: "It arrived" })).toBeNull();
    expect(document.body).toHaveTextContent(/subscribe to the topic.*battery use to Unrestricted/);

    fireEvent.click(button("Send test notice"));
    await screen.findByRole("button", { name: "It arrived" });
    expect(turnOn).not.toHaveBeenCalled();
    fireEvent.click(button("It arrived"));
    await waitFor(() => expect(turnOn).toHaveBeenCalledOnce());
  });

  it("stays off, with what to check, when the test didn't arrive", async () => {
    show("off");
    fireEvent.click(screen.getByRole("switch"));
    fireEvent.click(button("Send test notice"));
    fireEvent.click(await screen.findByRole("button", { name: "It didn't arrive" }));
    expect(screen.getByRole("status")).toHaveTextContent("subscribed to the topic");
    expect(turnOn).not.toHaveBeenCalled();
  });

  it("doesn't ask whether a refused test arrived", async () => {
    sendTest.mockResolvedValue("refused");
    show("off");
    fireEvent.click(screen.getByRole("switch"));
    fireEvent.click(button("Send test notice"));
    expect(await screen.findByRole("alert")).toHaveTextContent("didn't accept");
    expect(screen.queryByRole("button", { name: "It arrived" })).toBeNull();
  });

  it.each(["failing", "stopped"] as const)("warns when notices are %s", (state) => {
    show(state);
    expect(screen.getByRole("alert")).toHaveTextContent("Omnigent notifies you itself");
    expect(button("Send test notice")).toBeEnabled();
  });

  it.each(["failing", "stopped"] as const)("promises no fallback in a browser when %s", (state) => {
    show(state, "web");
    expect(screen.getByRole("alert")).toHaveTextContent("this browser can't notify you instead");
    expect(document.body).not.toHaveTextContent("notifies you itself");
  });

  it("asks for a session when there is none to test with", async () => {
    sendTest.mockResolvedValue("no session");
    show("on");
    fireEvent.click(button("Send test notice"));
    expect(await screen.findByRole("status")).toHaveTextContent("Start a session first");
  });

  it("says when the server couldn't be told to stop", async () => {
    vi.spyOn(phonePush, "turnOffPhonePush").mockResolvedValue(false);
    show("on");
    fireEvent.click(screen.getByRole("switch"));
    expect(await screen.findByRole("alert")).toHaveTextContent("Try again");
  });
});
