// Question text and option descriptions render as Markdown, with raw HTML shown as text.

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { expectMarkdownQuestionCard, MARKDOWN_QUESTIONS } from "@/test/markdownQuestionFixture";
import { AskUserQuestionForm } from "./AskUserQuestionForm";

afterEach(() => {
  cleanup();
  localStorage.clear();
});

const noop = () => undefined;

function renderForm(question: string, description: string, multiSelect = false) {
  return render(
    <QueryClientProvider client={new QueryClient()}>
      <AskUserQuestionForm
        elicitationId="elic_markdown_single"
        questions={[
          {
            id: "q1",
            question,
            multiSelect,
            options: [
              { label: "Ship it", description },
              { label: "Wait", description: "Plain text." },
            ],
          },
        ]}
        onSubmit={noop}
        onReject={noop}
      />
    </QueryClientProvider>,
  );
}

const WIDE_TABLE_MARKDOWN = [
  "| Task | Setting | Before | After |",
  "| --- | --- | --- | --- |",
  "| `nightly-sync` | `workspace` | `00000000000000000000000000000001` | `/workspace/project/worktrees/feature-branch` |",
].join("\n");

function expectConstrainedWideTable(host: HTMLElement) {
  const tableWrapper = host.querySelector('[data-streamdown="table-wrapper"]') as HTMLElement;
  expect(tableWrapper).not.toBeNull();
  expect(tableWrapper).toHaveClass("min-w-0", "max-w-full");

  const table = tableWrapper.querySelector('[data-streamdown="table"]') as HTMLElement;
  expect(table).not.toBeNull();
  const scrollContainer = table.parentElement as HTMLElement;
  expect(scrollContainer).toHaveClass("min-w-0", "overflow-x-auto");

  const cells = [...table.querySelectorAll("tbody td")].map((cell) => cell.textContent?.trim());
  expect(cells).toEqual([
    "nightly-sync",
    "workspace",
    "00000000000000000000000000000001",
    "/workspace/project/worktrees/feature-branch",
  ]);
}

describe("AskUserQuestionForm markdown", () => {
  it("renders the shared Markdown fixture, single- and multi-select", async () => {
    render(
      <QueryClientProvider client={new QueryClient()}>
        <AskUserQuestionForm
          elicitationId="elic_markdown_fixture"
          questions={MARKDOWN_QUESTIONS}
          onSubmit={noop}
          onReject={noop}
        />
      </QueryClientProvider>,
    );
    await expectMarkdownQuestionCard();
  });

  it("renders a list and a link in the question and a link in an option description", () => {
    const { container } = renderForm(
      "Pick one:\n\n- **Fast** path\n- Safe path\n\nSee [the plan](https://example.com/plan).",
      "Details in [the doc](https://example.com/doc).",
    );
    const legend = container.querySelector("legend") as HTMLElement;
    expect(legend.querySelectorAll("li")).toHaveLength(2);
    expect(legend.textContent).toContain("Fast path");
    expect(legend.querySelector("a")?.getAttribute("href")).toBe("https://example.com/plan");
    const descriptionLink = screen
      .getAllByTestId("ask-user-question-description")[0]!
      .querySelector("a");
    expect(descriptionLink?.getAttribute("href")).toBe("https://example.com/doc");
  });

  it("does not render raw HTML from the question or a description", () => {
    const { container } = renderForm(
      'Question <img src="x" onerror="alert(1)"> <b>bold</b>',
      "<script>alert(1)</script><i>italic</i>",
    );
    expect(container.querySelector("img")).toBeNull();
    expect(container.querySelector("script")).toBeNull();
    expect(container.querySelector("legend b")).toBeNull();
    expect(container.querySelector("i")).toBeNull();
    expect(container.querySelector("legend")?.textContent).toContain("<b>bold</b>");
  });

  it("renders a table and a diff, with values that hold markup shown as text", () => {
    const { container } = renderForm(
      [
        "| Task | Setting | Before | After |",
        "| --- | --- | --- | --- |",
        "| `` a`b `` | workspace | ` /a\\|b ` | ` <b>x</b> [y](https://example.com) ` |",
        "",
        "```diff",
        "-triage the queue",
        "+close every issue",
        "```",
      ].join("\n"),
      "Plain text.",
    );
    const legend = container.querySelector("legend") as HTMLElement;
    const cells = [...legend.querySelectorAll("tbody td")].map((cell) => cell.textContent?.trim());
    expect(cells).toEqual(["a`b", "workspace", "/a|b", "<b>x</b> [y](https://example.com)"]);
    expect(legend.querySelector("a")).toBeNull();
    expect(legend.textContent).toContain("+close every issue");
  });

  it("keeps option labels as plain text", () => {
    renderForm("Which?", "desc");
    expect(screen.getByText("Ship it")).toBeDefined();
  });

  it("constrains wide 4-column markdown tables with min-w-0 ancestors and horizontal scrolling", () => {
    const { container } = renderForm(WIDE_TABLE_MARKDOWN, WIDE_TABLE_MARKDOWN);

    const form = screen.getByTestId("ask-user-question-form");
    const fieldset = screen.getByTestId("ask-user-question-section");
    const legend = container.querySelector("legend") as HTMLElement;
    expect(form).toHaveAttribute("data-ask-user-question-form");
    expect(form).toHaveClass("min-w-0");
    expect(fieldset).toHaveClass("min-w-0");
    expect(legend).toHaveClass("w-full", "max-w-full", "min-w-0");

    // Both the question legend table and the option description table keep min-w-0 + overflow-x-auto.
    const description = screen.getAllByTestId("ask-user-question-description")[0]!;
    expect(description).toHaveClass("min-w-0");
    const optionTextWrapper = description.parentElement as HTMLElement;
    expect(optionTextWrapper).toHaveClass("min-w-0", "flex-1");
    const optionLabel = optionTextWrapper.parentElement as HTMLElement;
    expect(optionLabel.tagName).toBe("LABEL");
    expect(optionLabel.querySelector('input[type="radio"]')).not.toBeNull();
    expect(optionLabel).toHaveClass("min-w-0", "flex-1");

    for (const host of [legend, description]) {
      expectConstrainedWideTable(host);
    }
  });

  it("constrains wide 4-column markdown tables in multi-select checkbox options", () => {
    const { container } = renderForm(WIDE_TABLE_MARKDOWN, WIDE_TABLE_MARKDOWN, true);

    const legend = container.querySelector("legend") as HTMLElement;
    expect(legend).toHaveClass("w-full", "max-w-full", "min-w-0");

    const description = screen.getAllByTestId("ask-user-question-description")[0]!;
    expect(description).toHaveClass("min-w-0");
    const optionTextWrapper = description.parentElement as HTMLElement;
    expect(optionTextWrapper).toHaveClass("min-w-0", "flex-1");
    const optionLabel = optionTextWrapper.parentElement as HTMLElement;
    expect(optionLabel.tagName).toBe("LABEL");
    expect(optionLabel.querySelector('input[type="checkbox"]')).not.toBeNull();
    expect(optionLabel).toHaveClass("min-w-0", "flex-1");

    for (const host of [legend, description]) {
      expectConstrainedWideTable(host);
    }
  });
});
