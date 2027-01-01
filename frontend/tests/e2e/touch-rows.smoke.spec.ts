import { expect, test } from "@playwright/test";

// Nothing hovers on a tablet, so a row cannot wait for that to show its buttons.
for (const { name, touch, want, shelf } of [
  { name: "a tablet shows", touch: true, want: "1", shelf: "0.6" },
  { name: "a mouse finds", touch: false, want: "0", shelf: "0" },
]) {
  test.describe(() => {
    test.use({
      viewport: { width: 1080, height: 810 },
      hasTouch: touch,
      isMobile: touch,
    });

    test(`${name} the buttons of an issue row`, async ({ page }) => {
      await page.route("**/api/series/991", async (route) => {
        if (route.request().method() !== "GET") {
          await route.fallback();
          return;
        }
        await route.fulfill({
          json: {
            comic: {
              ComicID: "991",
              ComicName: "Ultimate Wolverine",
              ComicYear: "2025",
              ComicPublisher: "Marvel",
              Status: "Active",
            },
            issues: [
              {
                IssueID: "touch-1",
                ComicID: "991",
                Issue_Number: "1",
                IssueName: "The first story",
                IssueDate: "2025-01-01",
                Status: "Skipped",
                displayState: "Skipped",
                fulfillment: "missing",
                missing: true,
                monitored: false,
              },
            ],
            annuals: [],
            summary: { total: 1, owned: 0, missing: 0 },
          },
        });
      });
      await page.route("**/api/config", async (route) => {
        if (route.request().method() !== "GET") {
          await route.fallback();
          return;
        }
        const config = (await (await route.fetch()).json()) as object;
        await route.fulfill({ json: { ...config, shelf_enabled: true } });
      });
      await page.goto("/series/991");

      const row = page
        .getByTestId("series-issue-list")
        .getByRole("row", { name: /The first story/ });
      const wantButton = row.getByRole("button", {
        name: "Want The first story",
      });
      await expect(wantButton).toHaveCSS("opacity", want);
      await expect(row.getByTestId("shelf-chip")).toHaveCSS("opacity", shelf);

      if (!touch) await row.hover();
      await expect(wantButton).toHaveCSS("opacity", "1");
    });
  });
}
