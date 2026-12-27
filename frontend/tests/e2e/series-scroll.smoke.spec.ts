import { expect, test, type Page } from "@playwright/test";

const ISSUE_COUNT = 30;

const makeIssues = (count: number) =>
  Array.from({ length: count }, (_, index) => {
    const number = index + 1;
    return {
      IssueID: `scroll-${number}`,
      ComicID: "991",
      Issue_Number: String(number),
      IssueName: `Scroll issue ${number}`,
      IssueDate: "2025-01-01",
      Status: "Wanted",
      displayState: "Wanted",
      acquisitionIntent: "policy",
      fulfillment: "missing",
      missing: true,
      monitored: true,
      eligible: true,
    };
  });

async function openSeries(
  page: Page,
  tallHeader = false,
  issueCount = ISSUE_COUNT,
  extra: Record<string, unknown> = {},
) {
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
          Description: tallHeader
            ? "A long catalog description with publication history and issue details. ".repeat(
                100,
              )
            : "Logan is the Ultimate Universe's deadliest assassin.",
        },
        searchProviders: tallHeader
          ? {
              available: ["GetComics", "NZBGeek", "Prowlarr", "Torznab"],
              override: {
                order: ["Prowlarr", "GetComics"],
                exclude: ["Torznab"],
              },
            }
          : undefined,
        issues: makeIssues(issueCount).map((issue) => ({ ...issue, ...extra })),
        annuals: [],
        summary: { total: issueCount, owned: 0, missing: issueCount },
      },
    });
  });

  await page.goto("/series/991");
  await expect(
    page.getByRole("heading", { name: "Ultimate Wolverine" }),
  ).toBeVisible();
}

// #947: a stacked hero must never leave the issue list at zero height.
for (const viewport of [
  { name: "phone portrait", width: 390, height: 844 },
  { name: "phone landscape", width: 844, height: 390 },
  { name: "short desktop", width: 1280, height: 600 },
]) {
  test(`series issue list is reachable by scrolling (${viewport.name})`, async ({
    page,
  }) => {
    await page.setViewportSize(viewport);
    await openSeries(page);

    const lastIssue = page.getByText(`Scroll issue ${ISSUE_COUNT}`, {
      exact: true,
    });
    await expect(lastIssue).not.toBeInViewport();

    await page
      .getByTestId("series-body-scroll")
      .evaluate((node) => node.scrollTo(0, node.scrollHeight));

    await expect(lastIssue).toBeInViewport();
  });
}

// The list's own width picks its columns: all eight from 952px, no type or arc
// from 640px, the phone layout below. The open sidebar takes 224px.
for (const { width, height, checkbox, type } of [
  { width: 1196, height: 620, checkbox: true, type: true },
  { width: 936, height: 471, checkbox: true, type: false },
  { width: 894, height: 471, checkbox: true, type: false },
  { width: 769, height: 471, checkbox: false, type: false },
]) {
  test(`series list fits its columns to its width (${width}x${height})`, async ({
    page,
  }) => {
    // Rows only offer Interactive Search when a search route is ready.
    await page.route("**/api/search/health", async (route) => {
      const response = await route.fetch();
      const json = (await response.json()) as Record<string, unknown>;
      await route.fulfill({ json: { ...json, viable_route: true } });
    });
    await page.setViewportSize({ width, height });
    await openSeries(page);

    const list = page.getByTestId("series-issue-list");
    await expect(
      list.getByRole("columnheader", { name: "type", exact: true }),
    ).toBeVisible({ visible: type });
    await expect(
      list.getByRole("checkbox", {
        name: "Select Scroll issue 1",
        exact: true,
      }),
    ).toBeVisible({ visible: checkbox });

    const search = list.getByRole("button", {
      name: "Interactive Search for Scroll issue 1",
      exact: true,
    });
    await search.scrollIntoViewIfNeeded();
    await expect(search).toBeInViewport({ ratio: 1 });
    const listBox = (await list.boundingBox())!;
    const searchBox = (await search.boundingBox())!;
    const size = await list.evaluate((node) => ({
      client: node.clientWidth,
      scroll: node.scrollWidth,
    }));
    expect(searchBox.x).toBeGreaterThanOrEqual(listBox.x);
    expect(searchBox.x + searchBox.width).toBeLessThanOrEqual(
      listBox.x + size.client,
    );
    expect(size.scroll).toBeLessThanOrEqual(size.client);
  });
}

test("series hero stays put while the issue list scrolls (desktop)", async ({
  page,
}, testInfo) => {
  await page.setViewportSize({ width: 1280, height: 1024 });
  await openSeries(page);

  const heading = page.getByRole("heading", { name: "Ultimate Wolverine" });
  const lastIssue = page.getByText(`Scroll issue ${ISSUE_COUNT}`, {
    exact: true,
  });
  await expect(lastIssue).not.toBeInViewport();

  await page
    .getByTestId("series-issue-list")
    .evaluate((node) => node.scrollTo(0, node.scrollHeight));

  await expect(lastIssue).toBeInViewport();
  await expect(heading).toBeInViewport();
  // The hero never leaves the split layout, so no compact bar appears.
  await expect(page.getByTestId("series-compact-bar")).toHaveCount(0);
  await testInfo.attach("short-header-split", {
    body: await page.screenshot(),
    contentType: "image/png",
  });
});

// The v2 header is bounded (clamped description, providers in Settings), so
// "tall" now means a viewport short enough that header + tabs leave under
// 400px for the issue list.
for (const viewport of [
  { width: 1280, height: 780 },
  { width: 1024, height: 760 },
]) {
  test(`tall series header lets the page scroll the issues into view (${viewport.width}x${viewport.height})`, async ({
    page,
  }, testInfo) => {
    await page.setViewportSize(viewport);
    await openSeries(page, true);
    const body = page.getByTestId("series-body-scroll");
    const list = page.getByTestId("series-issue-list");
    await expect
      .poll(() => body.evaluate((node) => getComputedStyle(node).overflowY))
      .toBe("auto");
    await expect
      .poll(() => list.evaluate((node) => node.clientHeight))
      .toBeGreaterThan(400);
    await page
      .getByText("Scroll issue 1", { exact: true })
      .evaluate((node) => node.scrollIntoView({ block: "start" }));
    await expect(
      page.getByText("Scroll issue 8", { exact: true }),
    ).toBeInViewport();
    await testInfo.attach(`tall-header-${viewport.width}x${viewport.height}`, {
      body: await page.screenshot(),
      contentType: "image/png",
    });
    await body.evaluate((node) => node.scrollTo(0, node.scrollHeight));
    await expect(
      page.getByText(`Scroll issue ${ISSUE_COUNT}`, { exact: true }),
    ).toBeInViewport();
    // With the hero scrolled away, the compact bar keeps the series in view.
    await expect(page.getByTestId("series-compact-bar")).toBeVisible();
    await expect.poll(() => list.evaluate((node) => node.scrollTop)).toBe(0);
  });
}

test("series layout rechecks available issue space after viewport resize", async ({
  page,
}) => {
  await page.setViewportSize({ width: 1280, height: 1400 });
  await openSeries(page, true);
  const body = page.getByTestId("series-body-scroll");
  await expect
    .poll(() => body.evaluate((node) => getComputedStyle(node).overflowY))
    .toBe("hidden");
  await page.setViewportSize({ width: 1280, height: 760 });
  await expect
    .poll(() => body.evaluate((node) => getComputedStyle(node).overflowY))
    .toBe("auto");
  await page.setViewportSize({ width: 1280, height: 1400 });
  await expect
    .poll(() => body.evaluate((node) => getComputedStyle(node).overflowY))
    .toBe("hidden");
});

test("selection toolbar rechecks issue space when it appears and disappears", async ({
  page,
}) => {
  await page.setViewportSize({ width: 1280, height: 1400 });
  await openSeries(page);
  const body = page.getByTestId("series-body-scroll");
  const list = page.getByTestId("series-issue-list");
  await expect
    .poll(() => body.evaluate((node) => getComputedStyle(node).overflowY))
    .toBe("hidden");
  const issueHeight = await list.evaluate((node) => node.clientHeight);
  await page.setViewportSize({ width: 1280, height: 1400 - issueHeight + 410 });
  await expect
    .poll(() => body.evaluate((node) => getComputedStyle(node).overflowY))
    .toBe("hidden");
  await page
    .getByRole("checkbox", { name: "Select Scroll issue 1", exact: true })
    .click();
  await expect(page.getByTestId("issue-selection-count")).toHaveText(
    "1 selected",
  );
  await expect
    .poll(() => body.evaluate((node) => getComputedStyle(node).overflowY))
    .toBe("auto");
  await page.getByRole("button", { name: "Clear", exact: true }).click();
  await expect
    .poll(() => body.evaluate((node) => getComputedStyle(node).overflowY))
    .toBe("hidden");
});

// Only the rows near the view are in the page, whichever element scrolls.
for (const { name, scroller, ...viewport } of [
  { name: "phone", scroller: "series-body-scroll", width: 390, height: 844 },
  {
    name: "desktop",
    scroller: "series-issue-list",
    width: 1280,
    height: 1024,
  },
]) {
  test(`long series renders the rows in view as it scrolls (${name})`, async ({
    page,
  }) => {
    await page.setViewportSize(viewport);
    await openSeries(page, false, 1000);
    const rows = page.getByTestId("series-issue-list").getByRole("row");
    const middle = page.getByText("Scroll issue 500", { exact: true });
    await expect(middle).toHaveCount(0);
    expect(await rows.count()).toBeLessThan(120);

    await page
      .getByTestId(scroller)
      .evaluate((node) => node.scrollTo(0, node.scrollHeight / 2));
    await expect(middle).toBeAttached();
    expect(await rows.count()).toBeLessThan(120);

    await page
      .getByTestId(scroller)
      .evaluate((node) => node.scrollTo(0, node.scrollHeight));
    await expect(
      page.getByText("Scroll issue 1000", { exact: true }),
    ).toBeInViewport();
    await expect(
      page.getByText("Scroll issue 990", { exact: true }),
    ).toBeInViewport();
  });
}

// Rows that wrap are taller than the space held for them until they render.
for (const anchoring of [true, false]) {
  test(`scrolling up into rows not seen yet does not jump (${anchoring ? "browser" : "no"} scroll anchoring)`, async ({
    page,
  }) => {
    if (!anchoring) {
      await page.addInitScript(() => {
        const supports = CSS.supports.bind(CSS) as (
          ...args: string[]
        ) => boolean;
        CSS.supports = (...args: string[]) =>
          args[0] !== "overflow-anchor" && supports(...args);
      });
    }
    await page.setViewportSize({ width: 390, height: 844 });
    await openSeries(page, false, 1000, {
      covered: true,
      holdingVolume: "12",
      acquisitionIntent: "skipped",
      intentExplicit: true,
    });
    const furthest = await page.getByTestId("series-body-scroll").evaluate(
      async (scroller, anchor) => {
        scroller.style.overflowAnchor = anchor;
        const settle = () =>
          new Promise((resolve) =>
            requestAnimationFrame(() =>
              requestAnimationFrame(() => setTimeout(resolve, 0)),
            ),
          );
        scroller.scrollTop = scroller.scrollHeight / 2;
        await settle();
        await settle();
        let worst = 0;
        for (let step = 0; step < 30; step += 1) {
          const row = [
            ...scroller.querySelectorAll('[role="row"][aria-rowindex]'),
          ].find((node) => node.getBoundingClientRect().top > 300)!;
          const before = row.getBoundingClientRect().top;
          scroller.scrollTop -= 150;
          await settle();
          const moved = row.getBoundingClientRect().top - before;
          worst = Math.max(worst, Math.abs(moved - 150));
        }
        return worst;
      },
      anchoring ? "auto" : "none",
    );
    expect(furthest).toBeLessThanOrEqual(2);
  });
}
