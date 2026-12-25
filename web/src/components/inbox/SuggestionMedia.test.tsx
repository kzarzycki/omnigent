import { cleanup, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import { SuggestionMedia } from "./SuggestionMedia";

vi.mock("@/lib/circuitBreakerApi", () => ({ resumeTrip: vi.fn(), stopTrip: vi.fn() }));

afterEach(cleanup);

const chart = {
  version: 1,
  type: "line",
  title: "Failures",
  x: ["a", "b"],
  series: [{ name: "n", values: [1, 2] }],
};

it("draws chart blocks and skips types this build does not know", () => {
  render(
    <SuggestionMedia
      itemId="sug_1"
      media={[
        { type: "svg", svg: "<svg/>" },
        { type: "chart", chart },
      ]}
    />,
  );

  expect(screen.getAllByTestId("inbox-suggestion-chart")).toHaveLength(1);
  expect(screen.queryByText("<svg/>")).toBeNull();
});

const breaker = {
  trip_id: "sess_root",
  stage: "interrupted",
  scope: "session",
  signal: "usd",
  mode: "enforce",
  summary: "$6.20 in 10m > $5.00",
  value: 6.2,
  threshold: 5,
  window_seconds: 600,
  session_title: null,
  harness: null,
  model: null,
  host: null,
  contributors: [],
  tool_calls: [],
};

it("draws a circuit_breaker block as the breaker card and skips a malformed one", () => {
  render(
    <MemoryRouter>
      <SuggestionMedia
        itemId="sug_1"
        media={[
          { type: "circuit_breaker", circuit_breaker: { trip_id: "x" } },
          { type: "circuit_breaker", circuit_breaker: breaker },
        ]}
      />
    </MemoryRouter>,
  );

  expect(screen.getAllByTestId("circuit-breaker-card")).toHaveLength(1);
  expect(screen.getByTestId("circuit-breaker-summary")).toHaveTextContent("$6.20 in 10m > $5.00");
});
