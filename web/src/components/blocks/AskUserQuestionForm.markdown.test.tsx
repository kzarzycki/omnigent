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

function renderForm(question: string, description: string) {
  return render(
    <QueryClientProvider client={new QueryClient()}>
      <AskUserQuestionForm
        elicitationId="elic_markdown_single"
        questions={[
          {
            id: "q1",
            question,
            multiSelect: false,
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
        "| `` a\`b `` | workspace | ` /a\\|b ` | ` <b>x</b> [y](https://example.com) ` |",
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
});
