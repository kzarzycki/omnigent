import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { Spinner } from "./spinner";

afterEach(cleanup);

describe("Spinner", () => {
  it("spins an HTML wrapper, not the svg, so Chrome can composite it on HiDPI screens", () => {
    render(<Spinner />);
    const spinner = screen.getByRole("status", { name: "Loading" });
    expect(spinner.tagName).toBe("SPAN");
    expect(spinner).toHaveClass("size-4", "animate-spin", "items-center", "justify-center");
    const svg = spinner.querySelector("svg");
    expect(svg).toHaveClass("size-full");
    expect(svg).not.toHaveClass("animate-spin");
    expect(svg).toHaveAttribute("aria-hidden", "true");
  });

  it("takes the caller's size, label and role", () => {
    render(<Spinner className="size-3.5 text-muted-foreground" aria-label="Loading cost" />);
    const spinner = screen.getByRole("status", { name: "Loading cost" });
    expect(spinner).toHaveClass("size-3.5", "text-muted-foreground");
    expect(spinner).not.toHaveClass("size-4");
  });

  it("can be hidden from screen readers beside a label", () => {
    render(<Spinner aria-hidden role="presentation" />);
    expect(screen.queryByRole("status")).toBeNull();
  });
});
