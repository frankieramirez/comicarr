import { expect, test } from "@playwright/test";

import { monitorBrowser } from "./support/browser-monitor";

const destinations = [
  { path: "/", label: "Dashboard" },
  { path: "/library", label: "Library" },
  // Chat leaves the app shell; "Back to Comicarr" is present whether or not an
  // AI provider is configured.
  { path: "/chat", label: "Back to Comicarr" },
  { path: "/search", label: "Search" },
  { path: "/wanted", label: "Wanted" },
  { path: "/activity", label: "Activity" },
  { path: "/settings", label: "Settings" },
];

test("protected core navigation renders without API regressions", async ({
  page,
}, testInfo) => {
  const browserMonitor = monitorBrowser(
    page,
    testInfo.project.use.baseURL as string,
  );

  for (const destination of destinations) {
    await page.goto(destination.path);
    await expect(page.getByText(destination.label).first()).toBeVisible();
  }

  await browserMonitor.expectClean();
});

test("SPA fallback serves authenticated deep links", async ({ page }) => {
  await page.goto("/wanted");

  await expect(page).toHaveURL(/\/wanted$/);
  await expect(page.getByText("Wanted").first()).toBeVisible();
  await page.reload();
  await expect(page.getByText("Wanted").first()).toBeVisible();
});

test("a navigation names the page and moves focus to its heading", async ({
  page,
}) => {
  await page.goto("/");
  await expect(page).toHaveTitle("Dashboard · Comicarr");

  await page.getByRole("link", { name: "Settings" }).first().click();

  await expect(page).toHaveTitle("Settings · Comicarr");
  await expect(page.getByRole("heading", { level: 1 })).toBeFocused();
});

test("the skip link jumps past the sidebar", async ({ page }) => {
  await page.goto("/settings");
  await expect(page.getByRole("heading", { level: 1 })).toBeVisible();

  await page.keyboard.press("Tab");
  await expect(
    page.getByRole("link", { name: "Skip to content" }),
  ).toBeFocused();
  await page.keyboard.press("Enter");

  await expect(page.locator("main")).toBeFocused();
});
