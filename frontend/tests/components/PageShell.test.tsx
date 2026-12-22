import { describe, expect, it } from "vitest";
import { render, screen } from "../test-utils";
import PageHeader from "@/components/layout/PageHeader";
import PageShell from "@/components/layout/PageShell";

describe("PageShell", () => {
  it("pins the header and scrolling body", () => {
    render(
      <PageShell header={<PageHeader title="Discover" />}>
        <p>body copy</p>
      </PageShell>,
    );

    const shell = screen.getByTestId("page-shell");
    expect(shell.className).toMatch(/flex h-full min-h-0 min-w-0 flex-col/);
    expect(screen.getByTestId("page-shell-header").className).toMatch(
      /shrink-0/,
    );
    const bodyClass = screen.getByTestId("page-shell-body").className;
    expect(bodyClass).toMatch(/flex-1/);
    expect(bodyClass).toMatch(/min-h-0/);
    expect(bodyClass).toMatch(/overflow-auto/);
    expect(screen.getByTestId("page-header")).toBeTruthy();
    expect(screen.getByText("body copy")).toBeTruthy();
  });
});
