import { describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { render, screen } from "../test-utils";
import {
  RouteError,
  RouteLoading,
  RouteNotFound,
} from "@/components/layout/RouteState";

function onlyHeading(): string | null {
  const headings = screen.getAllByRole("heading", { level: 1 });
  expect(headings).toHaveLength(1);
  return headings[0].textContent;
}

describe("route states", () => {
  it("names the page while it loads", () => {
    render(
      <RouteLoading title="Series">
        <div data-testid="skeleton" />
      </RouteLoading>,
    );
    expect(onlyHeading()).toBe("Series");
    expect(screen.getByTestId("skeleton")).toBeTruthy();
  });

  it("names the page and what failed, and retries", async () => {
    const onRetry = vi.fn();
    render(
      <RouteError
        title="Settings"
        message="Unable to load settings"
        error={new Error("network down")}
        onRetry={onRetry}
        isRetrying={false}
      />,
    );
    expect(onlyHeading()).toBe("Settings");
    expect(screen.getByText("Unable to load settings")).toBeTruthy();
    await userEvent.click(screen.getByRole("button", { name: "Try Again" }));
    expect(onRetry).toHaveBeenCalledOnce();
  });

  it("offers a way back when nothing is there", () => {
    render(
      <RouteNotFound
        title="Issue not found"
        description="It may have been removed."
        links={[
          { label: "Back to series", to: "/library/42" },
          { label: "Back to library", to: "/library" },
        ]}
      />,
    );
    expect(onlyHeading()).toBe("Issue not found");
    expect(
      screen.getAllByRole("link").map((link) => link.getAttribute("href")),
    ).toEqual(["/library/42", "/library"]);
  });
});
