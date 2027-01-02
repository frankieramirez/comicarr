import { beforeEach, describe, expect, it, vi } from "vitest";
import { waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { Route, Routes } from "react-router-dom";
import { http, HttpResponse } from "msw";
import { server } from "../mocks/server";
import { createTestQueryClient, render, screen } from "../test-utils";
import SeriesDetailPage from "@/pages/SeriesDetailPage";
import { UNCONFIGURED_SEARCH_HEALTH } from "../mocks/searchHealth";

const canonicalIssues = [
  {
    IssueID: "unknown",
    ComicID: "1",
    Issue_Number: "1",
    IssueName: "Unverified copy",
    IssueDate: "2025-01-01",
    Status: "Skipped",
    displayState: "Unknown",
    acquisitionIntent: "policy",
    fulfillment: "unknown",
    missing: true,
    monitored: true,
    eligible: false,
    eligibilityReason: "unknown",
  },
  {
    IssueID: "failed",
    ComicID: "1",
    Issue_Number: "2",
    IssueName: "Failed transfer",
    IssueDate: "2025-02-01",
    Status: "Failed",
    displayState: "Failed",
    acquisitionIntent: "skipped",
    intentExplicit: true,
    fulfillment: "failed",
    missing: true,
    monitored: false,
    eligible: false,
    eligibilityReason: "explicit_skip",
  },
  {
    IssueID: "archived",
    ComicID: "1",
    Issue_Number: "3",
    IssueName: "Archived edition",
    IssueDate: "2025-03-01",
    Status: "Archived",
    displayState: "Archived",
    acquisitionIntent: "policy",
    fulfillment: "archived",
    owned: true,
    archived: true,
    monitored: true,
  },
  {
    IssueID: "reserved",
    ComicID: "1",
    Issue_Number: "4",
    IssueName: "Reserved handoff",
    IssueDate: "2025-04-01",
    Status: "Reserved",
    displayState: "Reserved",
    acquisitionIntent: "policy",
    fulfillment: "reserved",
    inFlight: true,
    monitored: true,
  },
  {
    IssueID: "snatched",
    ComicID: "1",
    Issue_Number: "5",
    IssueName: "Accepted handoff",
    IssueDate: "2025-05-01",
    Status: "Snatched",
    displayState: "Snatched",
    acquisitionIntent: "policy",
    fulfillment: "snatched",
    inFlight: true,
    monitored: true,
  },
  {
    IssueID: "ignored",
    ComicID: "1",
    Issue_Number: "6",
    IssueName: "Explicitly ignored",
    IssueDate: "2025-06-01",
    Status: "Ignored",
    displayState: "Ignored",
    acquisitionIntent: "ignored",
    intentExplicit: true,
    fulfillment: "missing",
    missing: true,
    monitored: false,
  },
  {
    IssueID: "skipped",
    ComicID: "1",
    Issue_Number: "7",
    IssueName: "Explicitly skipped",
    IssueDate: "2025-07-01",
    Status: "Skipped",
    displayState: "Skipped",
    acquisitionIntent: "skipped",
    intentExplicit: true,
    fulfillment: "missing",
    missing: true,
    monitored: false,
  },
  {
    IssueID: "wanted",
    ComicID: "1",
    Issue_Number: "8",
    IssueName: "Ready to search",
    IssueDate: "2025-08-01",
    Status: "Wanted",
    displayState: "Wanted",
    acquisitionIntent: "wanted",
    intentExplicit: true,
    fulfillment: "missing",
    missing: true,
    monitored: true,
    eligible: true,
  },
  {
    IssueID: "downloaded",
    ComicID: "1",
    Issue_Number: "9",
    IssueName: "Downloaded despite skip",
    IssueDate: "2025-09-01",
    Status: "Downloaded",
    displayState: "Downloaded",
    acquisitionIntent: "skipped",
    intentExplicit: true,
    fulfillment: "downloaded",
    owned: true,
    monitored: false,
  },
];

const annual = {
  IssueID: "annual-1",
  ComicID: "1",
  Issue_Number: "Annual 1",
  IssueName: "Annual event",
  IssueDate: "2025-10-01",
  Status: "Wanted",
  displayState: "Wanted",
  acquisitionIntent: "policy",
  fulfillment: "missing",
  missing: true,
  monitored: true,
  eligible: true,
  annual: true,
};

function renderDetail() {
  return render(
    <Routes>
      <Route path="/library/:comicId" element={<SeriesDetailPage />} />
    </Routes>,
    { route: "/library/1", useMemoryRouter: true },
  );
}

/** Catalog, folder, providers and matching live on the Settings tab. */
async function renderDetailSettings() {
  const view = renderDetail();
  const settingsTab = await screen.findByRole("button", { name: "Settings" });
  await userEvent.setup().click(settingsTab);
  return view;
}

/** Secondary series actions live behind the ⋯ menu. */
async function openSeriesMenu(user: ReturnType<typeof userEvent.setup>) {
  await user.click(
    await screen.findByRole("button", { name: "More series actions" }),
  );
}

describe("SeriesDetailPage", () => {
  beforeEach(() => {
    server.use(
      http.get("/api/series/1", () =>
        HttpResponse.json({
          comic: {
            ComicID: "1",
            ComicName: "Absolute Batman",
            ComicYear: "2024",
            ComicPublisher: "DC Comics",
            Status: "Active",
            Have: 999,
            Total: 999,
          },
          issues: canonicalIssues,
          annuals: [annual],
          providerLinks: [
            {
              provider: "comicvine",
              label: "ComicVine",
              url: "https://comicvine.gamespot.com/volume/4050-1/",
            },
          ],
          summary: {
            total: 10,
            issues: 9,
            annuals: 1,
            owned: 2,
            archived: 1,
            inFlight: 2,
            missing: 6,
            monitored: 6,
            wanted: 2,
            skipped: 3,
            ignored: 1,
            failed: 1,
            unknown: 1,
            eligible: 2,
            completionPercent: 20,
          },
        }),
      ),
    );
  });

  it("points the search button at the fix when nothing can be searched", async () => {
    server.use(
      http.get("/api/search/health", () =>
        HttpResponse.json(UNCONFIGURED_SEARCH_HEALTH),
      ),
    );

    renderDetail();

    const fixes = await screen.findAllByRole("link", {
      name: "Add an indexer to search",
    });
    for (const fix of fixes)
      expect(fix.getAttribute("href")).toBe("/settings?section=search");
    expect(
      screen.queryByRole("button", { name: "Search all missing" }),
    ).toBeNull();
    expect(
      screen.queryAllByRole("button", { name: /^Interactive Search for/ }),
    ).toHaveLength(0);
  });

  it("shows last sync from LastUpdated and renders the description", async () => {
    server.use(
      http.get("/api/series/1", () =>
        HttpResponse.json({
          comic: {
            ComicID: "md-synced",
            ComicName: "One Piece",
            Status: "Active",
            LatestDate: "Unknown",
            LastUpdated: "2026-08-16 12:00:00",
            Description: "Pirates hunt the One Piece.",
          },
          issues: canonicalIssues,
          annuals: [],
          summary: { total: 0, owned: 0, missing: 0 },
        }),
      ),
    );
    renderDetail();
    expect(
      await screen.findByText(/last sync 2026-08-16 12:00:00/),
    ).toBeTruthy();
    expect(screen.getByText("Pirates hunt the One Piece.")).toBeTruthy();
    expect(screen.queryByText("unsynced")).toBeNull();
    const description = screen.getByTestId("series-description");
    expect(description.className.split(/\s+/)).toEqual(
      expect.arrayContaining(["max-h-40", "overflow-y-auto"]),
    );
  });

  it("opens before the cover and issues arrive and shows them when they do", async () => {
    const early = {
      ComicID: "1",
      ComicName: "Spawn",
      Status: "Loading",
      LatestDate: null,
    };
    const answer = (comic: object, issues: object[]) =>
      server.use(
        http.get("/api/series/1", () =>
          HttpResponse.json({ comic, issues, annuals: [] }),
        ),
      );
    answer(early, []);
    const queryClient = createTestQueryClient();
    render(
      <Routes>
        <Route path="/library/:comicId" element={<SeriesDetailPage />} />
      </Routes>,
      { route: "/library/1", useMemoryRouter: true, queryClient },
    );

    expect(await screen.findByText(/Nothing here yet/)).toBeTruthy();
    expect(screen.queryByRole("img", { name: "Spawn" })).toBeNull();

    answer(
      { ...early, LatestDate: "2025-04-01", ComicImageURL: "https://cv/1.jpg" },
      canonicalIssues,
    );
    await queryClient.invalidateQueries({ queryKey: ["series", "1"] });

    expect(await screen.findByRole("img", { name: "Spawn" })).toBeTruthy();
    expect(screen.queryByText(/Nothing here yet/)).toBeNull();
  });

  it("keeps a long overview from expanding past the issue list", async () => {
    const overview = Array.from(
      { length: 80 },
      (_, index) => `Al Simmons biography paragraph ${index + 1}.`,
    ).join(" ");
    server.use(
      http.get("/api/series/1", () =>
        HttpResponse.json({
          comic: {
            ComicID: "1",
            ComicName: "Spawn",
            Status: "Active",
            Description: overview,
          },
          issues: canonicalIssues,
          annuals: [],
          summary: { total: 10, owned: 2, missing: 6 },
        }),
      ),
    );
    const { container } = renderDetail();
    const description = await screen.findByTestId("series-description");
    const page = container.querySelector(".page-transition");
    expect(page?.className.split(/\s+/)).toEqual(
      expect.arrayContaining(["h-full", "min-h-0", "flex-col"]),
    );
    expect(description.className.split(/\s+/)).toEqual(
      expect.arrayContaining(["max-h-40", "overflow-y-auto"]),
    );
    expect(description.textContent).toContain(
      "Al Simmons biography paragraph 80.",
    );
    expect(await screen.findByText("Unverified copy")).toBeTruthy();
  });

  it("disconnects layout observers on unmount and observes the new body on remount", async () => {
    const originalResizeObserver = globalThis.ResizeObserver;
    const registrations: {
      targets: Set<Element>;
      disconnect: ReturnType<typeof vi.fn>;
    }[] = [];
    vi.stubGlobal(
      "ResizeObserver",
      class {
        targets = new Set<Element>();
        observe = (target: Element) => this.targets.add(target);
        unobserve = (target: Element) => this.targets.delete(target);
        disconnect = vi.fn(() => this.targets.clear());
        constructor() {
          registrations.push(this);
        }
      },
    );
    const mutationDisconnect = vi.spyOn(
      MutationObserver.prototype,
      "disconnect",
    );
    try {
      const first = renderDetail();
      const oldBody = await screen.findByTestId("series-body-scroll");
      const oldObserver = registrations.find((observer) =>
        observer.targets.has(oldBody),
      );
      expect(oldObserver).toBeDefined();
      mutationDisconnect.mockClear();
      first.unmount();
      expect(oldObserver?.targets.size).toBe(0);
      expect(oldObserver?.disconnect).toHaveBeenCalled();
      expect(mutationDisconnect).toHaveBeenCalled();
      const second = renderDetail();
      const newBody = await screen.findByTestId("series-body-scroll");
      expect(newBody).not.toBe(oldBody);
      const newObserver = registrations.find((observer) =>
        observer.targets.has(newBody),
      );
      expect(newObserver).toBeDefined();
      expect(newObserver).not.toBe(oldObserver);
      expect(
        registrations.some((observer) => observer.targets.has(oldBody)),
      ).toBe(false);
      mutationDisconnect.mockClear();
      second.unmount();
      expect(newObserver?.targets.size).toBe(0);
      expect(mutationDisconnect).toHaveBeenCalled();
    } finally {
      vi.stubGlobal("ResizeObserver", originalResizeObserver);
      mutationDisconnect.mockRestore();
    }
  });

  it.each([
    [399, false],
    [400, true],
  ])(
    "keeps split scrolling only with at least 400px for issues (%ipx)",
    async (remaining, fits) => {
      const bodyHeight = vi
        .spyOn(HTMLElement.prototype, "clientHeight", "get")
        .mockImplementation(function () {
          return this.dataset.testid === "series-body-scroll" ? 800 : 0;
        });
      const headerHeight = vi
        .spyOn(HTMLElement.prototype, "offsetHeight", "get")
        .mockImplementation(function () {
          return this.parentElement?.dataset.testid === "series-body-scroll" &&
            this === this.parentElement.firstElementChild
            ? 800 - remaining
            : 0;
        });
      try {
        renderDetail();
        const body = await screen.findByTestId("series-body-scroll");
        const list = screen.getByTestId("series-issue-list");
        await waitFor(() => {
          expect(body.classList.contains("split:overflow-hidden")).toBe(fits);
          expect(list.classList.contains("split:overflow-auto")).toBe(fits);
        });
      } finally {
        bodyHeight.mockRestore();
        headerHeight.mockRestore();
      }
    },
  );

  it("keeps the issue list in the same scroller as stacked mobile chrome", async () => {
    server.use(
      http.get("/api/series/1", () =>
        HttpResponse.json({
          comic: {
            ComicID: "1",
            ComicName: "Ultimate Wolverine",
            ComicYear: "2025",
            ComicPublisher: "Marvel",
            Status: "Active",
            Description: "Logan is the Ultimate Universe's deadliest assassin.",
          },
          issues: canonicalIssues,
          annuals: [],
          summary: { total: 10, owned: 2, missing: 6 },
        }),
      ),
    );
    const { container } = renderDetail();
    const body = await screen.findByTestId("series-body-scroll");
    const issues = screen.getByTestId("series-issue-list");
    const page = container.querySelector(".page-transition");

    expect(page?.className.split(/\s+/)).toEqual(
      expect.arrayContaining(["h-full", "min-h-0", "min-w-0", "flex-col"]),
    );
    expect(body.className.split(/\s+/)).toEqual(
      expect.arrayContaining([
        "flex-1",
        "min-h-0",
        "overflow-y-auto",
        "overflow-x-hidden",
      ]),
    );
    expect(issues.className.split(/\s+/)).toEqual(
      expect.arrayContaining(["md:overflow-x-auto"]),
    );
    expect(issues.className.split(/\s+/)).not.toContain("overflow-x-auto");
    expect(issues.className.split(/\s+/)).not.toContain("flex-1");
    // Its own width picks the columns, so nothing may force it wider.
    expect(issues.classList.contains("@container")).toBe(true);
    expect(issues.innerHTML).not.toMatch(/(?:^|[\s":])min-w-\[/);
    const issueRow = issues.querySelector(".grid.items-center");
    expect(issueRow?.className).toMatch(
      /grid-cols-\[42px_minmax\(0,1fr\)_auto_36px\]/,
    );
    expect(issueRow?.className).toMatch(
      /@\[640px\]:grid-cols-\[28px_42px_minmax\(0,1fr\)_/,
    );
    expect(issueRow?.className).toMatch(
      /@\[952px\]:grid-cols-\[28px_72px_42px_minmax\(0,1fr\)_/,
    );

    expect(body.contains(screen.getByTestId("series-description"))).toBe(true);
    expect(
      body.contains(screen.getByRole("button", { name: "Search all missing" })),
    ).toBe(true);
    expect(
      body.contains(
        screen.getByRole("button", {
          name: "More series actions",
        }),
      ),
    ).toBe(true);
    expect(body.contains(issues)).toBe(true);
    expect(screen.getByText("Unverified copy")).toBeTruthy();
    expect(screen.getByText("Downloaded despite skip")).toBeTruthy();
  });

  it("still reads unsynced when no refresh timestamp exists", async () => {
    server.use(
      http.get("/api/series/1", () =>
        HttpResponse.json({
          comic: {
            ComicID: "mal-unsynced",
            ComicName: "Akira",
            Status: "Active",
            LatestDate: "Unknown",
            LastUpdated: null,
          },
          issues: canonicalIssues,
          annuals: [],
          summary: { total: 0, owned: 0, missing: 0 },
        }),
      ),
    );
    renderDetail();
    expect(await screen.findByText(/unsynced/)).toBeTruthy();
    expect(screen.queryByText(/last sync/)).toBeNull();
  });

  it("loads the cover from the art proxy, never a MangaDex hotlink", async () => {
    server.use(
      http.get("/api/series/1", () =>
        HttpResponse.json({
          comic: {
            ComicID: "md-onepiece",
            ComicName: "One Piece",
            Status: "Active",
            ComicImage: "https://uploads.mangadex.org/covers/uuid/cover.jpg",
            ComicImageURL: "https://uploads.mangadex.org/covers/uuid/cover.jpg",
          },
          issues: canonicalIssues,
          annuals: [],
          summary: { total: 0, owned: 0, missing: 0 },
        }),
      ),
    );
    renderDetail();
    const cover = await screen.findByRole("img", { name: "One Piece" });
    expect(cover.getAttribute("src")).toBe("/api/metadata/art/md-onepiece");
  });

  it("links out to the series page on its metadata provider", async () => {
    renderDetail();
    const link = await screen.findByRole("link", { name: "View on ComicVine" });
    expect(link.getAttribute("href")).toBe(
      "https://comicvine.gamespot.com/volume/4050-1/",
    );
    expect(link.getAttribute("target")).toBe("_blank");
  });

  it("shows MyAnimeList and MangaDex when both ids exist", async () => {
    server.use(
      http.get("/api/series/1", () =>
        HttpResponse.json({
          comic: {
            ComicID: "mal-161890",
            ComicName: "Absolute Batman",
            Status: "Active",
          },
          issues: canonicalIssues,
          providerLinks: [
            {
              provider: "myanimelist",
              label: "MyAnimeList",
              url: "https://myanimelist.net/manga/161890",
            },
            {
              provider: "mangadex",
              label: "MangaDex",
              url: "https://mangadex.org/title/uuid-2",
            },
          ],
        }),
      ),
    );
    renderDetail();
    expect(
      (
        await screen.findByRole("link", { name: "View on MyAnimeList" })
      ).getAttribute("href"),
    ).toBe("https://myanimelist.net/manga/161890");
    expect(
      screen
        .getByRole("link", { name: "View on MangaDex" })
        .getAttribute("href"),
    ).toBe("https://mangadex.org/title/uuid-2");
  });

  it("deep-links to scoped Activity without embedding a feed", async () => {
    renderDetail();
    await screen.findByRole("heading", { level: 1, name: "Absolute Batman" });

    await openSeriesMenu(userEvent.setup());
    const activityLink = await screen.findByRole("menuitem", {
      name: "View activity for this series",
    });
    expect(activityLink.getAttribute("href")).toBe(
      "/activity?scope_type=series&scope_id=1",
    );
    // No embedded timeline feed on the detail page.
    expect(screen.queryByLabelText("Activity timeline")).toBeNull();
    expect(screen.queryByLabelText("Needs attention")).toBeNull();
  });

  it("persists a provider-independent content kind and refreshes the series", async () => {
    let contentType = "comic";
    let payload: unknown;
    let detailReads = 0;
    server.use(
      http.get("/api/series/1", () => {
        detailReads += 1;
        return HttpResponse.json({
          comic: {
            ComicID: "1",
            ComicName: "Absolute Batman",
            ComicYear: "2024",
            ComicPublisher: "DC Comics",
            Status: "Active",
            ContentType: contentType,
          },
          issues: canonicalIssues,
          annuals: [annual],
        });
      }),
      http.patch("/api/series/1/content-kind", async ({ request }) => {
        payload = await request.json();
        contentType = "manga";
        return HttpResponse.json({
          success: true,
          content_type: "manga",
          location_repointed: true,
          comic_location: "/manga/Absolute Batman",
          previous_location: "/comics/Absolute Batman (2024)",
        });
      }),
    );
    const user = userEvent.setup();
    await renderDetailSettings();

    expect(
      await screen.findByText(/Metadata still comes from ComicVine/),
    ).toBeTruthy();
    expect(
      screen.getByText(/Existing files and issue history stay unchanged/),
    ).toBeTruthy();
    expect(
      screen.getByText(/stores the series under that destination/),
    ).toBeTruthy();
    screen.getByRole("radio", { name: "Comic" }).focus();
    await user.keyboard("{ArrowRight}");

    await waitFor(() => expect(payload).toEqual({ content_type: "manga" }));
    await waitFor(() => expect(detailReads).toBeGreaterThan(1));
    expect(await screen.findByText("Content kind updated")).toBeTruthy();
    expect(
      screen.getByText(/Files already at the previous path were not moved/),
    ).toBeTruthy();
    expect(
      screen.getByRole("radio", { name: "Manga" }).getAttribute("aria-checked"),
    ).toBe("true");
    expect(screen.getByText(/Use manga chapter labels/)).toBeTruthy();
  });

  it("catalogs a series as a magazine", async () => {
    let contentType = "comic";
    let payload: unknown;
    server.use(
      http.get("/api/series/1", () =>
        HttpResponse.json({
          comic: {
            ComicID: "1",
            ComicName: "Nintendo Power",
            ComicYear: "1988",
            ComicPublisher: "Nintendo",
            Status: "Active",
            ContentType: contentType,
          },
          issues: canonicalIssues,
          annuals: [annual],
        }),
      ),
      http.patch("/api/series/1/content-kind", async ({ request }) => {
        payload = await request.json();
        contentType = "magazine";
        return HttpResponse.json({
          success: true,
          content_type: "magazine",
          location_repointed: true,
          comic_location: "/magazines/Nintendo Power (1988)",
          previous_location: "/comics/Nintendo Power (1988)",
        });
      }),
    );
    const user = userEvent.setup();
    await renderDetailSettings();

    await user.click(await screen.findByRole("radio", { name: "Magazine" }));

    await waitFor(() => expect(payload).toEqual({ content_type: "magazine" }));
    expect(
      await screen.findByText(/under the magazine destination/),
    ).toBeTruthy();
    await waitFor(() =>
      expect(
        screen
          .getByRole("radio", { name: "Magazine" })
          .getAttribute("aria-checked"),
      ).toBe("true"),
    );
  });

  it("shows a chosen library folder and the folders still holding files", async () => {
    server.use(
      http.get("/api/series/1", () =>
        HttpResponse.json({
          comic: {
            ComicID: "1",
            ComicName: "Absolute Batman",
            ComicYear: "2024",
            ComicPublisher: "DC Comics",
            Status: "Active",
            ComicLocation: "/magazines/Absolute Batman",
            LocationOverride: 1,
            RetainedLocations: '["/comics/Absolute Batman (2024)"]',
          },
          issues: canonicalIssues,
          annuals: [annual],
        }),
      ),
    );
    await renderDetailSettings();

    expect((await screen.findByTestId("series-folder")).textContent).toBe(
      "/magazines/Absolute Batman",
    );
    expect(screen.getByText("chosen")).toBeTruthy();
    expect(
      screen.getByText(
        "Earlier files are still read from /comics/Absolute Batman (2024).",
      ),
    ).toBeTruthy();
  });

  it("keeps the current kind and reports an API failure", async () => {
    server.use(
      http.patch("/api/series/1/content-kind", () =>
        HttpResponse.json({ detail: "save failed" }, { status: 500 }),
      ),
    );
    const user = userEvent.setup();
    await renderDetailSettings();

    await user.click(await screen.findByRole("radio", { name: "Manga" }));

    expect(await screen.findByText("Content kind not updated")).toBeTruthy();
    expect(
      screen.getByRole("radio", { name: "Comic" }).getAttribute("aria-checked"),
    ).toBe("true");
  });

  it("uses the canonical summary and shows annuals, evidence, and intent separately", async () => {
    const user = userEvent.setup();
    renderDetail();

    await screen.findByRole("heading", { level: 1, name: "Absolute Batman" });

    expect(
      screen.getByRole("img", { name: /^20% held: 2 of 10/ }),
    ).toBeTruthy();
    expect(screen.getByRole("button", { name: "All 10" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Have 2" })).toBeTruthy();
    // Wanted is missing and still searched; skipped or ignored is Not wanted.
    expect(screen.getByRole("button", { name: "Wanted 3" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Not wanted 3" })).toBeTruthy();
    expect(screen.getByText(/annuals: 1/)).toBeTruthy();
    expect(screen.getAllByText("Annual").length).toBeGreaterThan(0);
    const phoneAnnual = screen.getByTestId("phone-row-id");
    expect(phoneAnnual.textContent).toContain("Annual");
    expect(phoneAnnual.className).toMatch(/@\[952px\]:hidden/);

    for (const state of [
      "Unknown",
      "Failed",
      "Archived",
      "Reserved",
      "Snatched",
      "Ignored",
      "Skipped",
      "Wanted",
      "Downloaded",
    ]) {
      expect(screen.getAllByText(state).length).toBeGreaterThan(0);
    }
    expect(screen.getAllByText("intent: skipped").length).toBeGreaterThan(0);

    await user.click(screen.getByRole("button", { name: "Wanted 3" }));
    expect(screen.getByText("Unverified copy")).toBeTruthy();
    expect(screen.getByText("Ready to search")).toBeTruthy();
    expect(screen.getByText("Annual event")).toBeTruthy();
    expect(screen.queryByText("Explicitly skipped")).toBeNull();
    expect(screen.queryByText("Archived edition")).toBeNull();
    expect(screen.queryByText("Reserved handoff")).toBeNull();

    await user.click(screen.getByRole("button", { name: "Not wanted 3" }));
    expect(screen.getByText("Failed transfer")).toBeTruthy();
    expect(screen.getByText("Explicitly ignored")).toBeTruthy();
    expect(screen.getByText("Explicitly skipped")).toBeTruthy();
    expect(screen.queryByText("Ready to search")).toBeNull();
  });

  it("wants a not-wanted issue in one click", async () => {
    const statuses: string[] = [];
    server.use(
      http.put("/api/series/issues/:issueId/status", async ({ request }) => {
        const body = (await request.json()) as { status: string };
        statuses.push(body.status);
        return HttpResponse.json({ success: true });
      }),
    );
    const user = userEvent.setup();
    renderDetail();
    await screen.findByRole("heading", { level: 1, name: "Absolute Batman" });

    await user.click(screen.getByRole("button", { name: "Not wanted 3" }));
    await user.click(
      screen.getAllByRole("button", { name: /^Want .*Explicitly skipped/ })[0],
    );

    await waitFor(() => expect(statuses).toEqual(["Wanted"]));
  });

  function serveLedger(
    comic: Record<string, unknown>,
    issues: Record<string, unknown>[],
    extra: Record<string, unknown> = {},
  ) {
    server.use(
      http.get("/api/series/1", () =>
        HttpResponse.json({
          comic: {
            ComicID: "1",
            ComicName: "One-Punch Man",
            ComicYear: "2015",
            ComicPublisher: "VIZ",
            Status: "Active",
            ...comic,
          },
          issues,
          annuals: [],
          ...extra,
        }),
      ),
    );
  }

  const mangaPayload = {
    manga: {
      volumes: [
        {
          number: "3",
          firstChapter: "21",
          lastChapter: "30",
          rangeSource: "estimated",
          owned: false,
          inFlight: false,
          location: null,
        },
        {
          number: "2",
          firstChapter: "11",
          lastChapter: "20",
          rangeSource: "mangadex",
          owned: true,
          inFlight: false,
          location: "One-Punch Man v02.cbz",
        },
      ],
      progress: {
        volumesTotal: 3,
        volumesOwned: 1,
        volumesEstimated: 1,
        chaptersOwned: 1,
        chaptersGap: 10,
        segments: [
          { kind: "gap", from: "1", to: "10", count: 10 },
          { kind: "volume", from: "11", to: "20", count: 10 },
          { kind: "wanted", from: "21", to: "30", count: 10 },
          { kind: "chapter", from: "31", to: "31", count: 1 },
        ],
      },
    },
  };

  it("shows which chapters a volume you have covers, and lists the volumes", async () => {
    serveLedger(
      { ContentType: "manga" },
      [
        ledgerRow("15", {
          chapterNumber: "15",
          holdingVolume: "2",
          covered: true,
          displayState: "Covered",
          missing: false,
        }),
        ledgerRow("25", {
          chapterNumber: "25",
          holdingVolume: "3",
          holdingEstimated: true,
        }),
      ],
      mangaPayload,
    );
    const user = userEvent.setup();
    renderDetail();

    await screen.findByRole("heading", { level: 1, name: "One-Punch Man" });

    expect(screen.getByTestId("covered-by-volume").textContent).toBe(
      "in vol 2",
    );
    expect(screen.getByText("~3")).toBeTruthy();
    expect(screen.getByRole("button", { name: "In a volume 1" })).toBeTruthy();
    expect(
      screen.getByRole("img", {
        name: "1 of 3 volumes, 1 chapter files",
      }),
    ).toBeTruthy();

    await user.click(screen.getByRole("button", { name: /^Volumes/ }));
    const owned = await screen.findByTestId("manga-volume-2");
    expect(owned.textContent).toContain("One-Punch Man v02.cbz");
    expect(screen.getByTestId("manga-volume-3").textContent).toContain(
      "estimated",
    );
    expect(screen.getByTestId("manga-volume-estimates")).toBeTruthy();
  });

  it("saves the chapter a volume ends at", async () => {
    serveLedger(
      { ContentType: "manga" },
      [ledgerRow("25", { chapterNumber: "25" })],
      mangaPayload,
    );
    const bodies: unknown[] = [];
    server.use(
      http.patch("/api/series/1/volumes/3", async ({ request }) => {
        bodies.push(await request.json());
        return HttpResponse.json({ success: true });
      }),
    );
    const user = userEvent.setup();
    renderDetail();

    await screen.findByRole("heading", { level: 1, name: "One-Punch Man" });
    await user.click(screen.getByRole("button", { name: /^Volumes/ }));
    await user.click(
      await screen.findByRole("button", {
        name: "Edit the chapters in volume 3",
      }),
    );
    const last = screen.getByLabelText("Ends at chapter");
    await user.clear(last);
    await user.type(last, "28");
    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => expect(bodies).toEqual([{ last_chapter: "28" }]));
  });

  it("wants an ignored volume again", async () => {
    serveLedger(
      { ContentType: "manga" },
      [ledgerRow("25", { chapterNumber: "25" })],
      {
        manga: {
          ...mangaPayload.manga,
          volumes: mangaPayload.manga.volumes.map((volume) =>
            volume.number === "3" ? { ...volume, ignored: true } : volume,
          ),
        },
      },
    );
    const bodies: unknown[] = [];
    server.use(
      http.patch("/api/series/1/volumes/3", async ({ request }) => {
        bodies.push(await request.json());
        return HttpResponse.json({ success: true });
      }),
    );
    const user = userEvent.setup();
    renderDetail();

    await screen.findByRole("heading", { level: 1, name: "One-Punch Man" });
    await user.click(screen.getByRole("button", { name: /^Volumes/ }));
    const row = await screen.findByTestId("manga-volume-3");
    expect(row.textContent).toContain("Ignored");
    await user.click(
      screen.getByRole("button", { name: "Want volume 3 again" }),
    );

    await waitFor(() => expect(bodies).toEqual([{ wanted: true }]));
  });

  function ledgerRow(id: string, extra: Record<string, unknown>) {
    return {
      IssueID: id,
      ComicID: "1",
      Issue_Number: id,
      IssueName: `Row ${id}`,
      IssueDate: "2025-01-01",
      Status: "Wanted",
      displayState: "Wanted",
      missing: true,
      monitored: true,
      ...extra,
    };
  }

  it("names a ComicVine manga ledger by its volumes, not chapters", async () => {
    // ComicVine models a licensed manga's English volumes as the series'
    // issues: the volume lands in `number` and VolumeNumber is never written.
    // This is the shape One-Punch Man actually arrives in.
    serveLedger({ ContentType: "manga" }, [
      ledgerRow("1", { number: "1" }),
      ledgerRow("2", { number: "2" }),
    ]);
    renderDetail();

    await screen.findByRole("heading", { level: 1, name: "One-Punch Man" });

    expect(screen.getByTestId("ledger-label").textContent).toBe("Volumes");
    expect(screen.getAllByText("Volume")).toHaveLength(4);
    expect(screen.getAllByTestId("phone-row-id")).toHaveLength(2);
    expect(screen.queryByText("Chapter")).toBeNull();
  });

  it("names a manga ledger by its volumes when VolumeNumber is written", async () => {
    serveLedger({ ContentType: "manga" }, [
      ledgerRow("1", { volumeNumber: "1" }),
      ledgerRow("2", { volumeNumber: "2" }),
    ]);
    renderDetail();

    await screen.findByRole("heading", { level: 1, name: "One-Punch Man" });

    expect(screen.getByTestId("ledger-label").textContent).toBe("Volumes");
    expect(screen.getAllByText("Volume")).toHaveLength(4);
    expect(screen.getAllByTestId("phone-row-id")).toHaveLength(2);
    expect(screen.queryByText("Chapter")).toBeNull();
  });

  it("names a MangaDex chapter ledger by its chapters", async () => {
    serveLedger({ ContentType: "manga" }, [
      ledgerRow("1", { chapterNumber: "1" }),
      ledgerRow("2", { chapterNumber: "2", volumeNumber: "1" }),
    ]);
    renderDetail();

    await screen.findByRole("heading", { level: 1, name: "One-Punch Man" });

    expect(screen.getByTestId("ledger-label").textContent).toBe("Chapters");
    // The second row carries both numbers; the chapter is the more specific
    // claim, so it must not read as a volume.
    expect(screen.getAllByText("Chapter")).toHaveLength(4);
    expect(screen.getAllByTestId("phone-row-id")).toHaveLength(2);
    expect(screen.queryByText("Volume")).toBeNull();
  });

  it("names a blended ledger as both and counts each kind", async () => {
    serveLedger({ ContentType: "manga" }, [
      ledgerRow("1", { volumeNumber: "1" }),
      ledgerRow("2", { volumeNumber: "2" }),
      ledgerRow("3", { chapterNumber: "17" }),
    ]);
    renderDetail();

    await screen.findByRole("heading", { level: 1, name: "One-Punch Man" });

    expect(screen.getByTestId("ledger-label").textContent).toBe(
      "Volumes & chapters",
    );
    expect(screen.getByTestId("ledger-facets").textContent).toBe(
      "3 · volumes: 2 · chapters: 1",
    );
  });

  it("falls back to chapters for a manga ledger carrying no numbers", async () => {
    // A synthesised placeholder row: no issue number under either spelling,
    // so there is nothing on the row to read a kind off.
    serveLedger({ ContentType: "manga" }, [
      ledgerRow("1", { Issue_Number: "", number: null }),
    ]);
    renderDetail();

    await screen.findByRole("heading", { level: 1, name: "One-Punch Man" });

    expect(screen.getByTestId("ledger-label").textContent).toBe("Chapters");
  });

  it("keeps calling a comic ledger issues and leaves its type blank", async () => {
    serveLedger({ ComicName: "Invincible" }, [
      ledgerRow("1", {}),
      ledgerRow("2", {}),
    ]);
    renderDetail();

    await screen.findByRole("heading", { level: 1, name: "Invincible" });

    expect(screen.getByTestId("ledger-label").textContent).toBe("Issues");
    expect(screen.queryByText("Volume")).toBeNull();
    expect(screen.queryByText("Chapter")).toBeNull();
  });

  it("claims arc grouping only when a row actually carries an arc", async () => {
    serveLedger({ ComicName: "Invincible" }, [ledgerRow("1", {})]);
    renderDetail();

    await screen.findByRole("heading", { level: 1, name: "Invincible" });
    expect(screen.getByTestId("ledger-facets").textContent).toBe("1");
  });

  it("still claims arc grouping when a row carries an arc", async () => {
    serveLedger({ ComicName: "Invincible" }, [
      ledgerRow("1", { Arc: "Reboot" }),
    ]);
    renderDetail();

    await screen.findByRole("heading", { level: 1, name: "Invincible" });
    expect(screen.getByTestId("ledger-facets").textContent).toBe(
      "1 · grouped by arc",
    );
  });

  it("renders sentinel/null/empty issue dates as — and keeps valid ISO dates", async () => {
    server.use(
      http.get("/api/series/1", () =>
        HttpResponse.json({
          comic: {
            ComicID: "1",
            ComicName: "Date Edge Cases",
            ComicYear: "2024",
            ComicPublisher: "DC Comics",
            Status: "Active",
            Have: 0,
            Total: 4,
          },
          issues: [
            {
              IssueID: "sentinel",
              ComicID: "1",
              Issue_Number: "1",
              IssueName: "Sentinel release",
              releaseDate: "0000-00-00",
              issueDate: "0000-00-00",
              Status: "Wanted",
              displayState: "Wanted",
              missing: true,
              monitored: true,
            },
            {
              IssueID: "null-date",
              ComicID: "1",
              Issue_Number: "2",
              IssueName: "Null dates",
              releaseDate: null,
              issueDate: null,
              Status: "Wanted",
              displayState: "Wanted",
              missing: true,
              monitored: true,
            },
            {
              IssueID: "empty-date",
              ComicID: "1",
              Issue_Number: "3",
              IssueName: "Empty dates",
              releaseDate: "",
              issueDate: "",
              Status: "Wanted",
              displayState: "Wanted",
              missing: true,
              monitored: true,
            },
            {
              IssueID: "valid-fallback",
              ComicID: "1",
              Issue_Number: "4",
              IssueName: "Valid cover date",
              releaseDate: "0000-00-00",
              issueDate: "2025-08-15",
              Status: "Wanted",
              displayState: "Wanted",
              missing: true,
              monitored: true,
            },
          ],
          annuals: [],
          summary: {
            total: 4,
            issues: 4,
            annuals: 0,
            owned: 0,
            archived: 0,
            inFlight: 0,
            missing: 4,
            monitored: 4,
            wanted: 4,
            skipped: 0,
            ignored: 0,
            failed: 0,
            unknown: 0,
            eligible: 4,
            completionPercent: 0,
          },
        }),
      ),
    );

    renderDetail();

    await screen.findByRole("heading", { level: 1, name: "Date Edge Cases" });
    expect(screen.getByText("Sentinel release")).toBeTruthy();
    expect(screen.getByText("Valid cover date")).toBeTruthy();
    expect(screen.getByText("2025-08-15")).toBeTruthy();
    expect(screen.queryByText("0000-00-00")).toBeNull();
    // Three unknown rows share the em dash placeholder used elsewhere on the page.
    expect(screen.getAllByText("—").length).toBeGreaterThanOrEqual(3);
  });

  it("previews once, requires confirmation, and follows the accepted durable run", async () => {
    let confirmationPayload: unknown;
    server.use(
      http.get("/api/series/1/search-missing/preview", () =>
        HttpResponse.json({
          success: true,
          comicId: "1",
          eligibleCount: 2,
          excludedCount: 8,
          eligible: [
            { issueId: "wanted", issueNumber: "8", entityType: "issue" },
            {
              issueId: "annual-1",
              issueNumber: "Annual 1",
              entityType: "annual",
            },
          ],
          excluded: [],
          route: { viable: true },
          canSearch: true,
          preview_token: "preview-token",
          fingerprint: "preview-fingerprint",
        }),
      ),
      http.post("/api/series/1/search-missing", async ({ request }) => {
        confirmationPayload = await request.json();
        return HttpResponse.json({
          success: true,
          status: "accepted",
          accepted: 2,
          rejected: 8,
          run_id: "run-1",
          message: "Queued 2 missing issue(s) for search",
        });
      }),
      http.get("/api/search/runs/run-1", () =>
        HttpResponse.json({
          success: true,
          run: {
            run_id: "run-1",
            command_kind: "search",
            trigger: "series_bulk",
            scope_type: "series",
            scope_id: "1",
            dispatch_state: "accepted",
            completion_state: "completed",
            accepted_count: 2,
            terminal_count: 2,
            succeeded_count: 1,
            no_match_count: 1,
            blocked_count: 0,
            failed_count: 0,
            created_at: "2026-07-11T00:00:00Z",
            updated_at: "2026-07-11T00:00:01Z",
            completed_at: "2026-07-11T00:00:01Z",
          },
          items: [],
        }),
      ),
    );

    const user = userEvent.setup();
    renderDetail();

    await user.click(
      await screen.findByRole("button", { name: "Search all missing" }),
    );
    expect(
      await screen.findByRole("heading", { name: "Search missing issues" }),
    ).toBeTruthy();
    expect(
      screen.getByText("2 eligible issues will be searched."),
    ).toBeTruthy();
    expect(
      screen.getByText("8 issues are excluded from this run."),
    ).toBeTruthy();

    await user.click(screen.getByRole("button", { name: "Confirm search" }));

    await waitFor(() => {
      expect(confirmationPayload).toEqual({
        confirm: true,
        preview_token: "preview-token",
        fingerprint: "preview-fingerprint",
      });
    });
    expect(await screen.findByText("Search run accepted")).toBeTruthy();
    expect(await screen.findByText("completed")).toBeTruthy();
    expect(screen.getByText("1 matched · 1 no match")).toBeTruthy();
  });

  it("explains how to recover when no safe route is ready", async () => {
    server.use(
      http.get("/api/series/1/search-missing/preview", () =>
        HttpResponse.json({
          success: true,
          comicId: "1",
          eligibleCount: 2,
          excludedCount: 8,
          route: { viable: false, reason: "path_not_ready" },
          canSearch: false,
        }),
      ),
    );

    const user = userEvent.setup();
    renderDetail();

    await user.click(
      await screen.findByRole("button", { name: "Search all missing" }),
    );

    expect(
      await screen.findByText("Search configuration needs attention"),
    ).toBeTruthy();
    expect(
      screen.getByText(
        "Comicarr cannot read the download folder, or none is set. Check it in Download client settings, along with any container mounts.",
      ),
    ).toBeTruthy();
    expect(screen.getByText("path_not_ready")).toBeTruthy();
    expect(
      screen
        .getByRole("button", { name: "Confirm search" })
        .hasAttribute("disabled"),
    ).toBe(true);
  });

  it("links a missing provider blocker to search provider settings", async () => {
    server.use(
      http.get("/api/series/1/search-missing/preview", () =>
        HttpResponse.json({
          success: true,
          comicId: "1",
          eligibleCount: 2,
          excludedCount: 8,
          route: { viable: false, reason: "provider_not_configured" },
          canSearch: false,
        }),
      ),
    );

    const user = userEvent.setup();
    renderDetail();

    await user.click(
      await screen.findByRole("button", { name: "Search all missing" }),
    );

    expect(
      await screen.findByText(
        "No Usenet indexer is configured. Add and enable one in Search settings.",
      ),
    ).toBeTruthy();
    expect(
      screen
        .getByRole("link", { name: "Open search settings" })
        .getAttribute("href"),
    ).toBe("/settings?section=search");
  });

  it("starts Interactive Search for a series issue in place", async () => {
    let searchBody: unknown;
    server.use(
      http.post("/api/search/interactive", async ({ request }) => {
        searchBody = await request.json();
        return HttpResponse.json({
          session_id: "session-issue",
          entity_type: "issue",
          entity_id: "wanted",
          series_id: "1",
          state: "complete",
          candidate_count: 0,
          progress: {
            provider_total: 0,
            provider_completed: 0,
            current_provider: null,
          },
          provider_failures: [],
          created_at: "2026-08-12T04:00:00Z",
          expires_at: "2026-08-12T04:10:00Z",
          candidates: [],
        });
      }),
    );
    const user = userEvent.setup();
    renderDetail();

    await screen.findByText("Ready to search");
    await user.click(
      screen.getByRole("button", {
        name: "Interactive Search for Ready to search",
      }),
    );

    await waitFor(() => {
      expect(searchBody).toEqual({
        entity_type: "issue",
        entity_id: "wanted",
      });
    });
    expect(
      await screen.findByRole("heading", { name: "Review releases" }),
    ).toBeTruthy();
  });

  it("starts Interactive Search for an annual in place", async () => {
    let searchBody: unknown;
    server.use(
      http.post("/api/search/interactive", async ({ request }) => {
        searchBody = await request.json();
        return HttpResponse.json({
          session_id: "session-annual",
          entity_type: "annual",
          entity_id: "annual-1",
          series_id: "1",
          state: "complete",
          candidate_count: 0,
          progress: {
            provider_total: 0,
            provider_completed: 0,
            current_provider: null,
          },
          provider_failures: [],
          created_at: "2026-08-12T04:00:00Z",
          expires_at: "2026-08-12T04:10:00Z",
          candidates: [],
        });
      }),
    );
    const user = userEvent.setup();
    renderDetail();

    await screen.findByText("Annual event");
    await user.click(
      screen.getByRole("button", {
        name: "Interactive Search for Annual event",
      }),
    );

    await waitFor(() => {
      expect(searchBody).toEqual({
        entity_type: "annual",
        entity_id: "annual-1",
      });
    });
    expect(
      await screen.findByRole("heading", { name: "Review releases" }),
    ).toBeTruthy();
  });

  it("starts Interactive Search for missing issues on the series", async () => {
    let searchBody: unknown;
    server.use(
      http.post("/api/search/interactive", async ({ request }) => {
        searchBody = await request.json();
        return HttpResponse.json({
          session_id: "session-series",
          entity_type: "series",
          entity_id: "1",
          series_id: "1",
          state: "complete",
          candidate_count: 0,
          progress: {
            provider_total: 0,
            provider_completed: 0,
            current_provider: null,
          },
          provider_failures: [],
          created_at: "2026-08-12T04:00:00Z",
          expires_at: "2026-08-12T04:10:00Z",
          candidates: [],
        });
      }),
    );
    const user = userEvent.setup();
    renderDetail();

    await openSeriesMenu(user);
    await user.click(
      await screen.findByRole("menuitem", {
        name: "Interactive Search for missing issues",
      }),
    );

    await waitFor(() => {
      expect(searchBody).toEqual({
        entity_type: "series",
        entity_id: "1",
      });
    });
    expect(
      await screen.findByRole("heading", { name: "Review releases" }),
    ).toBeTruthy();
    expect(
      screen.getByText(/pack can cover several missing issues/i),
    ).toBeTruthy();
  });

  it("starts an unfiltered all-indexer search from Browse releases", async () => {
    let searchBody: unknown;
    server.use(
      http.post("/api/search/interactive", async ({ request }) => {
        searchBody = await request.json();
        return HttpResponse.json({
          session_id: "session-unfiltered",
          entity_type: "series",
          entity_id: "1",
          series_id: "1",
          state: "complete",
          candidate_count: 0,
          progress: {
            provider_total: 0,
            provider_completed: 0,
            current_provider: null,
          },
          provider_failures: [],
          created_at: "2026-08-12T04:00:00Z",
          expires_at: "2026-08-12T04:10:00Z",
          candidates: [],
        });
      }),
    );
    const user = userEvent.setup();
    renderDetail();

    await openSeriesMenu(user);
    await user.click(
      await screen.findByRole("menuitem", {
        name: "Browse every indexer's releases for this series",
      }),
    );

    await waitFor(() => {
      expect(searchBody).toEqual({
        entity_type: "series",
        entity_id: "1",
        mode: "unfiltered",
      });
    });
    expect(
      await screen.findByRole("heading", { name: "Review releases" }),
    ).toBeTruthy();
    expect(screen.getByText(/Unfiltered ·/)).toBeTruthy();
  });

  describe("issue status menu", () => {
    function captureStatusCalls() {
      const calls: { issueId: string; body: unknown }[] = [];
      server.use(
        http.put(
          "/api/series/issues/:issueId/status",
          async ({ params, request }) => {
            calls.push({
              issueId: String(params.issueId),
              body: await request.json(),
            });
            return HttpResponse.json({ success: true, entity_type: "issue" });
          },
        ),
      );
      return calls;
    }

    function captureBulkCalls(failing: string[] = []) {
      const calls: { ids: string[] }[] = [];
      server.use(
        http.post("/api/series/issues/bulk-status", async ({ request }) => {
          const body = (await request.json()) as { ids: string[] };
          calls.push(body);
          return HttpResponse.json({
            results: body.ids.map((id) =>
              failing.includes(id)
                ? { id, success: false, error: `Issue not found: ${id}` }
                : { id, success: true },
            ),
          });
        }),
      );
      return calls;
    }

    it("sets one row's status from its badge menu", async () => {
      const calls = captureStatusCalls();
      const user = userEvent.setup();
      renderDetail();
      await screen.findByRole("heading", { level: 1, name: "Absolute Batman" });

      await user.click(
        screen.getByRole("button", {
          name: /Change status for Explicitly skipped$/,
        }),
      );
      await user.click(await screen.findByRole("menuitem", { name: "Wanted" }));

      await waitFor(() => expect(calls).toHaveLength(1));
      expect(calls[0]).toEqual({
        issueId: "skipped",
        body: { status: "Wanted", entity_type: "issue" },
      });
    });

    it("targets the annuals table for an annual row", async () => {
      const calls = captureStatusCalls();
      const user = userEvent.setup();
      renderDetail();
      await screen.findByRole("heading", { level: 1, name: "Absolute Batman" });

      await user.click(
        screen.getByRole("button", { name: /Change status for Annual event$/ }),
      );
      await user.click(
        await screen.findByRole("menuitem", { name: "Archived" }),
      );

      await waitFor(() => expect(calls).toHaveLength(1));
      expect(calls[0]).toEqual({
        issueId: "annual-1",
        body: { status: "Archived", entity_type: "annual" },
      });
    });

    it("applies a bulk status to selected rows and clears the selection", async () => {
      const calls = captureBulkCalls();
      const user = userEvent.setup();
      renderDetail();
      await screen.findByRole("heading", { level: 1, name: "Absolute Batman" });

      await user.click(
        screen.getByRole("checkbox", { name: "Select Explicitly skipped" }),
      );
      await user.click(
        screen.getByRole("checkbox", { name: "Select Annual event" }),
      );
      expect(screen.getByTestId("issue-selection-count").textContent).toBe(
        "2 selected",
      );

      await user.click(
        screen.getByRole("button", {
          name: "Set status on selected issues",
        }),
      );
      await user.click(await screen.findByRole("menuitem", { name: "Wanted" }));

      await waitFor(() => expect(calls).toHaveLength(2));
      expect(calls).toEqual([
        { ids: ["skipped"], status: "Wanted", entity_type: "issue" },
        { ids: ["annual-1"], status: "Wanted", entity_type: "annual" },
      ]);
      await waitFor(() =>
        expect(screen.queryByTestId("issue-selection-count")).toBeNull(),
      );
    });

    it("keeps only the rows that failed selected", async () => {
      captureBulkCalls(["annual-1"]);
      const user = userEvent.setup();
      renderDetail();
      await screen.findByRole("heading", { level: 1, name: "Absolute Batman" });

      for (const name of ["Select Explicitly skipped", "Select Annual event"])
        await user.click(screen.getByRole("checkbox", { name }));
      await user.click(
        screen.getByRole("button", { name: "Set status on selected issues" }),
      );
      await user.click(await screen.findByRole("menuitem", { name: "Wanted" }));

      expect(
        await screen.findByText(
          "1 of 2 issues marked wanted — 1 failed: Issue not found: annual-1",
        ),
      ).toBeTruthy();
      expect(screen.getByTestId("issue-selection-count").textContent).toBe(
        "1 selected",
      );
      expect(
        screen
          .getByRole("checkbox", { name: "Select Annual event" })
          .getAttribute("aria-checked"),
      ).toBe("true");
    });

    it("blocks row edits and selection changes while bulk status is pending", async () => {
      let finishFirstRequest: (() => void) | undefined;
      const firstRequest = new Promise<void>((resolve) => {
        finishFirstRequest = resolve;
      });
      const calls: string[] = [];
      server.use(
        http.post("/api/series/issues/bulk-status", async ({ request }) => {
          const { ids } = (await request.json()) as { ids: string[] };
          calls.push(...ids);
          if (calls.length === 1) await firstRequest;
          return HttpResponse.json({
            results: ids.map((id) => ({ id, success: true })),
          });
        }),
      );
      const user = userEvent.setup();
      renderDetail();
      await screen.findByRole("heading", { level: 1, name: "Absolute Batman" });

      await user.click(
        screen.getByRole("checkbox", { name: "Select Explicitly skipped" }),
      );
      await user.click(
        screen.getByRole("button", { name: "Set status on selected issues" }),
      );
      await user.click(await screen.findByRole("menuitem", { name: "Wanted" }));
      await waitFor(() => expect(calls).toEqual(["skipped"]));

      // The page answers first; the rows follow.
      await waitFor(() =>
        expect(
          screen
            .getByRole("button", {
              name: /Change status for Annual event$/,
            })
            .hasAttribute("disabled"),
        ).toBe(true),
      );
      await user.click(
        screen.getByRole("checkbox", { name: "Select Annual event" }),
      );
      await user.click(
        screen.getByRole("checkbox", { name: "Select all visible issues" }),
      );
      expect(
        screen.getByRole("button", { name: "Clear" }).hasAttribute("disabled"),
      ).toBe(true);
      expect(
        screen.getByRole("button", { name: "Select" }).hasAttribute("disabled"),
      ).toBe(true);
      expect(screen.getByTestId("issue-selection-count").textContent).toBe(
        "1 selected",
      );

      finishFirstRequest?.();
      await waitFor(() =>
        expect(screen.queryByTestId("issue-selection-count")).toBeNull(),
      );
      expect(calls).toEqual(["skipped"]);
    });

    it("selects only the filtered rows with the header checkbox", async () => {
      const missingCount = [...canonicalIssues, annual].filter(
        (row) => row.missing === true && row.monitored !== false,
      ).length;
      const user = userEvent.setup();
      renderDetail();
      await screen.findByRole("heading", { level: 1, name: "Absolute Batman" });

      await user.click(
        screen.getByRole("button", { name: `Wanted ${missingCount}` }),
      );
      await user.click(
        screen.getByRole("checkbox", { name: "Select all visible issues" }),
      );

      expect(screen.getByTestId("issue-selection-count").textContent).toBe(
        `${missingCount} selected`,
      );
    });

    const setStatus = async (
      user: ReturnType<typeof userEvent.setup>,
      name: string,
    ) => {
      await user.click(
        screen.getByRole("button", { name: "Set status on selected issues" }),
      );
      await user.click(await screen.findByRole("menuitem", { name }));
    };

    it("leaves the issues you have alone when all are set to Wanted", async () => {
      const calls = captureBulkCalls();
      const user = userEvent.setup();
      renderDetail();
      await screen.findByRole("heading", { level: 1, name: "Absolute Batman" });

      await user.click(
        screen.getByRole("checkbox", { name: "Select all visible issues" }),
      );
      await setStatus(user, "Wanted");

      expect(
        await screen.findByText(
          "2 issues you already have were left as they are",
        ),
      ).toBeTruthy();
      const sent = calls.flatMap(({ ids }) => ids);
      expect(sent).toHaveLength(canonicalIssues.length + 1 - 2);
      expect(sent).not.toContain("archived");
      expect(sent).not.toContain("downloaded");
      expect(screen.queryByTestId("issue-selection-count")).toBeNull();
    });

    it.each([
      { status: "Wanted", rows: ["Downloaded despite skip"] },
      {
        status: "Skipped",
        rows: ["Downloaded despite skip", "Explicitly skipped"],
      },
    ])("sets every ticked row to $status: $rows", async ({ status, rows }) => {
      const calls = captureBulkCalls();
      const user = userEvent.setup();
      renderDetail();
      await screen.findByRole("heading", { level: 1, name: "Absolute Batman" });

      for (const row of rows)
        await user.click(
          screen.getByRole("checkbox", { name: `Select ${row}` }),
        );
      await setStatus(user, status);

      await waitFor(() => expect(calls).toHaveLength(1));
      expect(calls[0].ids).toHaveLength(rows.length);
      expect(calls[0].ids).toContain("downloaded");
      expect(screen.queryByText(/already have/)).toBeNull();
    });

    it("does not touch ticked rows that the filter hides", async () => {
      const calls = captureBulkCalls();
      const user = userEvent.setup();
      renderDetail();
      await screen.findByRole("heading", { level: 1, name: "Absolute Batman" });

      await user.click(
        screen.getByRole("checkbox", { name: "Select all visible issues" }),
      );
      await user.click(screen.getByRole("button", { name: /^Have \d/ }));
      expect(screen.getByTestId("issue-selection-count").textContent).toBe(
        "2 selected",
      );
      await setStatus(user, "Archived");

      await waitFor(() => expect(calls).toHaveLength(1));
      expect([...calls[0].ids].sort()).toEqual(["archived", "downloaded"]);
    });

    it("lets a narrow list tick issues once Select is pressed", async () => {
      const user = userEvent.setup();
      renderDetail();
      await screen.findByRole("heading", { level: 1, name: "Absolute Batman" });
      const list = screen.getByTestId("series-issue-list");
      const select = screen.getByRole("button", { name: "Select" });
      const setStatus = () =>
        screen.getByRole("button", { name: "Set status on selected issues" });
      expect(select.getAttribute("aria-pressed")).toBe("false");
      expect(list.hasAttribute("data-selecting")).toBe(false);

      await user.click(select);
      expect(select.getAttribute("aria-pressed")).toBe("true");
      expect(document.activeElement).toBe(select);
      expect(list.hasAttribute("data-selecting")).toBe(true);
      expect(setStatus().hasAttribute("disabled")).toBe(true);

      await user.click(
        screen.getByRole("checkbox", { name: "Select all visible issues" }),
      );
      expect(setStatus().hasAttribute("disabled")).toBe(false);

      // Leaving the mode hides the tick boxes, so it must also untick them.
      await user.click(select);
      expect(select.getAttribute("aria-pressed")).toBe("false");
      expect(list.hasAttribute("data-selecting")).toBe(false);
      expect(screen.queryByTestId("issue-selection-count")).toBeNull();
    });

    it("labels the delete control instead of an icon-only affordance", async () => {
      renderDetail();
      await screen.findByRole("heading", { level: 1, name: "Absolute Batman" });
      await openSeriesMenu(userEvent.setup());
      expect(
        await screen.findByRole("menuitem", { name: "Delete" }),
      ).toBeTruthy();
    });
  });
});
