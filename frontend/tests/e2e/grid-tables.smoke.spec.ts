import { expect, test, type Locator, type Page } from "@playwright/test";

async function assertTitleTakesHalfTheRow(row: Locator) {
  const title = row.locator("[data-grid-title]");
  const rowBox = await row.boundingBox();
  const titleBox = await title.boundingBox();
  expect(rowBox).toBeTruthy();
  expect(titleBox).toBeTruthy();
  expect(titleBox!.width).toBeGreaterThanOrEqual(rowBox!.width * 0.5);
}

async function assertNoHorizontalScroll(container: Locator) {
  const overflowed = await container.evaluate(
    (node) => node.scrollWidth > node.clientWidth + 1,
  );
  expect(overflowed).toBe(false);
}

test("search list and weekly pull keep the title readable on a phone", async ({
  page,
}) => {
  await page.route("**/api/search/comics", async (route) => {
    if (route.request().method() !== "POST") {
      await route.fallback();
      return;
    }
    await route.fulfill({
      contentType: "application/json",
      json: {
        results: [
          {
            comicid: "12345",
            name: "Amazing Spider-Man",
            comicyear: "2022",
            issues: 75,
            publisher: "Marvel",
          },
        ],
        pagination: { total: 1, limit: 20, offset: 0, returned: 1 },
      },
    });
  });
  await page.route("**/api/weekly?**", async (route) => {
    await route.fulfill({
      contentType: "application/json",
      json: {
        week: "41",
        year: "2026",
        start: "2026-10-11",
        end: "2026-10-17",
        offset: 0,
        prev: { week: "40", year: "2026" },
        next: { week: "42", year: "2026" },
        source: "stored",
        rows: [
          {
            COMIC: "Absolute Batman",
            ISSUE: "19",
            PUBLISHER: "DC Comics",
            SHIPDATE: "2026-08-12",
            STATUS: "Wanted",
            ComicID: "comic-1",
            rowid: 1,
            in_library: false,
            library_issue_id: null,
            issue_status: null,
            state: "not_in_library",
          },
        ],
      },
    });
  });
  await page.route("**/api/config", async (route) => {
    if (route.request().method() !== "GET") {
      await route.fallback();
      return;
    }
    const response = await route.fetch();
    const json = (await response.json()) as Record<string, unknown>;
    await route.fulfill({
      contentType: "application/json",
      json: { ...json, comicvine_api_set: true, comicvine_enabled: true },
    });
  });

  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("/search?q=spider&type=comic&view=list");
  const searchRow = page.getByTestId("search-result-row").first();
  await expect(searchRow).toBeVisible();
  await expect(searchRow.getByTestId("phone-row-id")).toBeVisible();
  await expect(searchRow.getByTestId("phone-row-id")).toContainText("2022");
  await expect(searchRow.getByTestId("phone-row-id")).toContainText("Marvel");
  await assertTitleTakesHalfTheRow(searchRow);
  await assertNoHorizontalScroll(page.getByTestId("search-results-table"));

  await page.goto("/releases?view=all");
  const weeklyRow = page.getByTestId("weekly-release-row").first();
  await expect(weeklyRow).toBeVisible();
  await expect(weeklyRow.getByTestId("phone-row-id")).toBeVisible();
  await expect(weeklyRow.getByTestId("phone-row-id")).toContainText("#19");
  await assertTitleTakesHalfTheRow(weeklyRow);
  await assertNoHorizontalScroll(page.getByTestId("weekly-releases-table"));

  await page.setViewportSize({ width: 1280, height: 900 });
  await page.goto("/search?q=spider&type=comic&view=list");
  // v2 Add a series keeps publisher and year in one meta line at every width.
  const desktopSearch = page
    .getByTestId("search-result-row")
    .first()
    .getByTestId("phone-row-id");
  await expect(desktopSearch).toBeVisible();
  await expect(desktopSearch).toContainText("Marvel");
  await expect(desktopSearch).toContainText("2022");
  await page.goto("/releases?view=all");
  const desktopWeekly = page
    .getByTestId("weekly-release-row")
    .locator(".\\@max-3xl\\:hidden");
  await expect(desktopWeekly.filter({ hasText: /^DC Comics$/ })).toBeVisible();
  await expect(desktopWeekly.filter({ hasText: /^#19$/ })).toBeVisible();
});

// The open menu takes 224px of the window, which once left the names 0 to 25px.
for (const width of [768, 834, 1024]) {
  test(`lists keep their names beside the menu (${width}px)`, async ({
    page,
  }) => {
    await page.route("**/api/wanted/series?*", (route) =>
      route.fulfill({
        json: {
          series: [
            {
              comicid: "comic-1",
              comic_name: "Absolute Batman",
              kind: "comic",
              missing: 12,
              which: "#4, #7, #9, +9",
              why: "queued",
              buckets: { not_found: 0, searching: 0, queued: 12 },
              max_attempts: 0,
              last_searched_at: null,
            },
          ],
          counts: { all: 12, not_found: 0, searching: 0, queued: 12 },
          pagination: { total: 1, limit: 50, offset: 0, has_more: false },
        },
      }),
    );
    await page.route("**/api/weekly?*", (route) =>
      route.fulfill({
        json: {
          week: "41",
          year: "2026",
          start: "2026-10-11",
          end: "2026-10-17",
          offset: 0,
          prev: { week: "40", year: "2026" },
          next: { week: "42", year: "2026" },
          source: "stored",
          rows: [
            {
              COMIC: "Absolute Batman",
              ISSUE: "19",
              PUBLISHER: "DC Comics",
              SHIPDATE: "2026-10-14",
              STATUS: "Skipped",
              ComicID: "comic-1",
              rowid: 1,
              in_library: false,
              library_issue_id: null,
              issue_status: null,
              state: "not_in_library",
            },
          ],
        },
      }),
    );
    await page.route("**/api/storyarcs", (route) =>
      route.fulfill({
        json: [
          {
            StoryArcID: "arc-1",
            StoryArc: "Absolute Batman",
            TotalIssues: 9,
            Have: 4,
            Total: 9,
            percent: 44,
            SpanYears: "2026",
            CV_ArcID: null,
            Publisher: "DC Comics",
            ArcImage: null,
          },
        ],
      }),
    );
    await page.setViewportSize({ width, height: 1080 });

    for (const path of ["/wanted", "/releases?view=all", "/story-arcs"]) {
      await page.goto(path);
      const name = page
        .locator("main .truncate", { hasText: "Absolute Batman" })
        .first();
      await expect(name).toBeVisible();
      const cutOff = await name.evaluate(
        (node) => node.scrollWidth - node.clientWidth,
      );
      expect(cutOff, path).toBe(0);
    }
    await page.goto("/releases?view=all");
    await expect(
      page.getByRole("button", { name: "Add Absolute Batman" }),
    ).toBeInViewport({ ratio: 1 });
  });
}

test("series issue status stays in the phone viewport", async ({
  page,
}: {
  page: Page;
}) => {
  await page.route("**/api/series/991", async (route, request) => {
    if (request.method() !== "GET") {
      await route.fallback();
      return;
    }
    await route.fulfill({
      contentType: "application/json",
      json: {
        comic: {
          ComicID: "991",
          ComicName: "Ultimate Wolverine",
          ComicYear: "2025",
          ComicPublisher: "Marvel",
          Status: "Active",
          Description: "Logan is the Ultimate Universe's deadliest assassin.",
        },
        issues: [
          {
            IssueID: "scroll-1",
            ComicID: "991",
            Issue_Number: "1",
            IssueName: "Scroll issue 1",
            IssueDate: "2025-01-01",
            Status: "Wanted",
            displayState: "Wanted",
            acquisitionIntent: "policy",
            fulfillment: "missing",
            missing: true,
            monitored: true,
            eligible: true,
          },
        ],
        annuals: [
          {
            IssueID: "scroll-annual",
            ComicID: "991",
            Issue_Number: "1",
            IssueName: "Annual 1",
            IssueDate: "2025-06-01",
            Status: "Wanted",
            displayState: "Wanted",
            annual: true,
            acquisitionIntent: "policy",
            fulfillment: "missing",
            missing: true,
            monitored: true,
            eligible: true,
          },
        ],
        summary: { total: 1, owned: 0, missing: 1 },
      },
    });
  });

  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("/series/991");
  await expect(
    page.getByRole("heading", { name: "Ultimate Wolverine" }),
  ).toBeVisible();
  const status = page
    .getByTestId("series-issue-list")
    .locator("[data-grid-status]")
    .first();
  await expect(status).toBeVisible();
  // Phone stacks the hero above the list (#948); the AC is no *horizontal*
  // scroll to reach status, not that the first row is above the fold.
  await status.scrollIntoViewIfNeeded();
  await expect(status).toBeInViewport();
  const box = await status.boundingBox();
  expect(box).toBeTruthy();
  expect(box!.x + box!.width).toBeLessThanOrEqual(390);
  const annualBadge = page
    .getByTestId("series-issue-list")
    .getByTestId("phone-row-id");
  await annualBadge.scrollIntoViewIfNeeded();
  await expect(annualBadge).toBeVisible();
  await expect(annualBadge).toContainText("Annual");
  await assertNoHorizontalScroll(page.getByTestId("series-issue-list"));

  // The tick boxes have no column here until Select asks for them.
  const select = page.getByRole("button", { name: "Select", exact: true });
  const tick = page.getByRole("checkbox", { name: "Select Annual 1" });
  await expect(tick).toBeHidden();
  await select.click();
  await tick.click();
  await expect(page.getByText("1 selected")).toBeInViewport();
  await assertNoHorizontalScroll(page.getByTestId("series-issue-list"));
  await select.click();
  await expect(tick).toBeHidden();

  await page.setViewportSize({ width: 1280, height: 844 });
  await expect(select).toBeHidden();
  await expect(tick).toBeVisible();
});
