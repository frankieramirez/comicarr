import { expect, test } from "@playwright/test";

test("ticking a setting far down the page does not scroll the whole page", async ({
  page,
}) => {
  await page.setViewportSize({ width: 1280, height: 720 });
  await page.goto("/settings?section=media");
  const heading = page.getByRole("heading", { name: "Settings", level: 1 });
  const row = page.locator("label", { hasText: "Lowercase filenames" });
  await expect(row).toBeVisible();
  await row.scrollIntoViewIfNeeded();
  const checkbox = page.getByRole("checkbox", { name: /Lowercase filenames/ });
  const before = await checkbox.isChecked();

  await row.click();

  await expect(checkbox).toBeChecked({ checked: !before });
  await expect(heading).toBeInViewport();
  await expect(row).toBeInViewport();
  expect(
    await page.evaluate(() => {
      const root = document.documentElement;
      return [window.scrollY, root.scrollHeight - root.clientHeight];
    }),
  ).toEqual([0, 0]);
});
