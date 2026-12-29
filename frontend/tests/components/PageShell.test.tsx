import { describe, expect, it, vi } from "vitest";
import { render, screen } from "../test-utils";
import PageHeader, { Tab, TabRow } from "@/components/layout/PageHeader";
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

describe("TabRow", () => {
  it("brings the current tab into view and leaves the page where it is", () => {
    const scrollPage = vi.fn();
    Element.prototype.scrollIntoView = scrollPage;
    const rects = vi
      .spyOn(Element.prototype, "getBoundingClientRect")
      .mockImplementation(function (this: Element) {
        const isTab = this.tagName === "BUTTON";
        return new DOMRect(isTab ? 350 : 0, 0, isTab ? 90 : 400, 30);
      });
    render(
      <TabRow ariaLabel="Views">
        <Tab active label="Settings" onClick={() => {}} />
      </TabRow>,
    );
    rects.mockRestore();

    expect(screen.getByRole("group", { name: "Views" }).scrollLeft).toBe(40);
    expect(scrollPage).not.toHaveBeenCalled();
  });
});
