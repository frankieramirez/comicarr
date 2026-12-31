import { describe, expect, it } from "vitest";
import { waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { server } from "../mocks/server";
import { createTestQueryClient, render, screen } from "../test-utils";
import ImportPage from "@/pages/ImportPage";
import type { ImportGroup } from "@/types";

type ImportFile = ImportGroup["files"][number];

function makeFile(overrides: Partial<ImportFile> = {}): ImportFile {
  return {
    impID: "imp-1",
    ComicFilename: "chapter 1.cbz",
    ComicLocation: "/imports/Manga A/chapter 1.cbz",
    IssueNumber: "1",
    ComicYear: null,
    Status: "Unmatched",
    IgnoreFile: 0,
    MatchConfidence: null,
    SuggestedComicID: null,
    SuggestedComicName: null,
    SuggestedIssueID: null,
    MatchSource: null,
    ...overrides,
  };
}

function makeGroup(overrides: Partial<ImportGroup> = {}): ImportGroup {
  const files = overrides.files ?? [
    makeFile(),
    makeFile({
      impID: "imp-2",
      ComicFilename: "chapter 2.cbz",
      ComicLocation: "/imports/Manga A/chapter 2.cbz",
      IssueNumber: "2",
    }),
  ];

  return {
    DynamicName: "folder:manga-a",
    ComicName: "Manga A",
    Volume: null,
    ComicYear: null,
    FileCount: files.length,
    Status: "Unmatched",
    SRID: null,
    ComicID: null,
    MatchConfidence: null,
    SuggestedComicID: null,
    SuggestedComicName: null,
    files,
    ...overrides,
  };
}

function libraryImport(overrides: Record<string, unknown> = {}) {
  return HttpResponse.json({
    waiting: 0,
    added: 0,
    stopped: 0,
    failed: 0,
    failures: [],
    ...overrides,
  });
}

describe("ImportPage", () => {
  it.each([
    [true, "Matched files are filed into the library."],
    [
      false,
      "Matched files stay here. They are not added to the library folder.",
    ],
  ])(
    "says where the files of the inbox end up (imp_move %s)",
    async (imp_move, note) => {
      server.use(
        http.get("/api/config", () =>
          HttpResponse.json({ import_dir: "/imports", imp_move }),
        ),
      );
      render(<ImportPage />);

      expect(await screen.findByText(note)).toBeTruthy();
      expect(Boolean(screen.queryByText(/The files stay where they are/))).toBe(
        !imp_move,
      );
    },
  );

  it("says after Scan now that files are still being copied", async () => {
    server.use(
      http.get("/api/config", () =>
        HttpResponse.json({ import_dir: "/imports" }),
      ),
      http.post("/api/import/refresh", () =>
        HttpResponse.json({ success: true, message: "", arriving: 2 }),
      ),
    );
    render(<ImportPage />);

    const scan = await screen.findByRole("button", { name: "Scan now" });
    await waitFor(() => expect(scan.hasAttribute("disabled")).toBe(false));
    await userEvent.click(scan);

    await screen.findByText(/2 files are still being copied/);
  });

  it("hydrates and displays a comic scan started from another page", async () => {
    server.use(
      http.get("/api/import/comic/progress", () =>
        HttpResponse.json({
          status: "scanning",
          progress: {
            series_found: 12,
            series_matched: 8,
            current_series: "Absolute Batman",
          },
          scan_id: null,
          results: null,
        }),
      ),
    );

    render(<ImportPage />);

    expect(await screen.findByText("Absolute Batman")).toBeTruthy();
    expect(screen.getByRole("button", { name: "scanning" })).toBeTruthy();
  });

  it("keeps a background comic scan failure visible", async () => {
    server.use(
      http.get("/api/import/comic/progress", () =>
        HttpResponse.json({
          status: "error",
          progress: { errors: ["ComicVine is unavailable"] },
          scan_id: null,
          results: null,
        }),
      ),
    );

    render(<ImportPage />);

    expect((await screen.findByRole("alert")).textContent).toContain(
      "Comic library scan failed: ComicVine is unavailable",
    );
  });

  it("shows when an existing comic series was reconciled from disk", async () => {
    server.use(
      http.get("/api/import/comic/progress", () =>
        HttpResponse.json({
          status: "completed",
          progress: { series_reconciled: 1 },
          scan_id: "scan-1",
          results: [
            {
              series_name: "Absolute Batman (2024)",
              file_count: 22,
              matched: false,
              already_in_library: true,
              reconciled: true,
              existing_comic_id: "160294",
              match: null,
            },
          ],
        }),
      ),
    );

    render(<ImportPage />);

    expect(
      await screen.findByText(/No new series found in directory/),
    ).toBeTruthy();
    expect(
      screen.getByText("Reconciled 1 existing comic series."),
    ).toBeTruthy();
  });

  it("puts matched scan candidates first and sorts each group alphabetically", async () => {
    server.use(
      http.get("/api/import/comic/progress", () =>
        HttpResponse.json({
          status: "completed",
          progress: {},
          scan_id: "scan-1",
          results: [
            { series_name: "Zeta Unmatched", file_count: 1, matched: false },
            {
              series_name: "Zeta Matched",
              file_count: 1,
              matched: true,
              match: {
                comicid: "2",
                name: "Zeta Match Metadata",
                confidence: 100,
              },
            },
            { series_name: "Alpha Unmatched", file_count: 1, matched: false },
            {
              series_name: "Alpha Matched",
              file_count: 1,
              matched: true,
              match: {
                comicid: "1",
                name: "Alpha Match Metadata",
                confidence: 100,
              },
            },
          ],
        }),
      ),
    );

    render(<ImportPage />);

    const alphaMatched = await screen.findByText("Alpha Matched");
    const zetaMatched = screen.getByText("Zeta Matched");
    const alphaUnmatched = screen.getByText("Alpha Unmatched");
    const zetaUnmatched = screen.getByText("Zeta Unmatched");

    expect(
      alphaMatched.compareDocumentPosition(zetaMatched) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(
      zetaMatched.compareDocumentPosition(alphaUnmatched) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(
      alphaUnmatched.compareDocumentPosition(zetaUnmatched) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
  });

  it("clears queued manga results and says the import runs in the background", async () => {
    let scanStarted = false;
    let confirmed = false;
    server.use(
      http.get("/api/import/manga/progress", () =>
        HttpResponse.json({
          status: scanStarted ? "completed" : null,
          progress: {},
          scan_id: scanStarted && !confirmed ? "scan-1" : null,
          results:
            scanStarted && !confirmed
              ? [
                  {
                    series_name: "Berserk",
                    file_count: 42,
                    matched: true,
                    match: {
                      comicid: "mal-33",
                      name: "Berserk",
                      year: "1989",
                      confidence: 100,
                      source: "mal",
                    },
                  },
                ]
              : null,
        }),
      ),
      http.post("/api/import/manga/scan", () => {
        scanStarted = true;
        return HttpResponse.json({ success: true, message: "started" });
      }),
      http.get("/api/import/library", () =>
        libraryImport({ waiting: confirmed ? 1 : 0 }),
      ),
      http.post("/api/import/manga/confirm", () => {
        confirmed = true;
        return HttpResponse.json({ success: true, queued: 1 });
      }),
    );

    const user = userEvent.setup();
    render(<ImportPage />);

    const scanButtons = await screen.findAllByRole("button", { name: "scan" });
    await user.click(scanButtons[1]);
    await user.click(
      await screen.findByRole("button", { name: "Import Selected (1)" }),
    );

    expect((await screen.findByRole("status")).textContent).toContain(
      "Importing in the background, 1 series left",
    );
    expect(
      screen.queryByRole("button", { name: "Import Selected (1)" }),
    ).toBeNull();
  });

  it("clears queued comic results with the comic progress key", async () => {
    let confirmed = false;
    server.use(
      http.get("/api/import/comic/progress", () =>
        HttpResponse.json({
          status: "completed",
          progress: {},
          scan_id: confirmed ? null : "scan-1",
          results: confirmed
            ? null
            : [
                {
                  series_name: "Absolute Batman",
                  file_count: 22,
                  matched: true,
                  match: {
                    comicid: "160294",
                    name: "Absolute Batman",
                    year: "2024",
                    publisher: "DC Comics",
                    confidence: 100,
                  },
                },
              ],
        }),
      ),
      http.get("/api/import/library", () =>
        libraryImport({ waiting: confirmed ? 1 : 0 }),
      ),
      http.post("/api/import/comic/confirm", () => {
        confirmed = true;
        return HttpResponse.json({ success: true, queued: 1 });
      }),
    );

    const user = userEvent.setup();
    render(<ImportPage />);

    await user.click(
      await screen.findByRole("button", { name: "Import Selected (1)" }),
    );

    expect((await screen.findByRole("status")).textContent).toContain(
      "Importing in the background, 1 series left",
    );
    expect(
      screen.queryByRole("button", { name: "Import Selected (1)" }),
    ).toBeNull();
  });

  it("shows what the import could not add and why, and retries it", async () => {
    let retried = false;
    server.use(
      http.get("/api/import/library", () =>
        retried
          ? libraryImport({ waiting: 23, added: 8 })
          : libraryImport({
              added: 8,
              failed: 23,
              failures: [
                {
                  comicid: "1",
                  name: "Saga",
                  reason: "metadata_fetch_failed",
                },
                { comicid: "2", name: null, reason: "Already in the library" },
              ],
            }),
      ),
      http.post("/api/import/library/retry", () => {
        retried = true;
        return HttpResponse.json({ queued: 23 });
      }),
    );

    const user = userEvent.setup();
    render(<ImportPage />);

    const status = await screen.findByRole("status");
    expect(status.textContent).toContain("Import finished");
    expect(status.textContent).toContain(
      "8 series added · 23 series could not be added",
    );
    const rows = within(status).getAllByRole("listitem");
    expect(rows.map((row) => row.textContent)).toEqual([
      "Saga The metadata provider did not return this series.",
      "2 Already in the library",
    ]);
    expect(
      within(status)
        .getByRole("link", { name: "See each series in Activity" })
        .getAttribute("href"),
    ).toBe("/activity");
    expect(
      within(status).queryByRole("button", { name: "Stop import" }),
    ).toBeNull();

    await user.click(
      within(status).getByRole("button", { name: "Retry failed" }),
    );

    await within(status).findByText(/23 series left/);
    expect(
      within(status).queryByRole("button", { name: "Retry failed" }),
    ).toBeNull();
  });

  it("stops the series that are still waiting", async () => {
    let stopped = false;
    server.use(
      http.get("/api/import/library", () =>
        stopped
          ? libraryImport({ added: 3, stopped: 97 })
          : libraryImport({ added: 3, waiting: 97 }),
      ),
      http.post("/api/import/library/stop", () => {
        stopped = true;
        return HttpResponse.json({ stopped: 97 });
      }),
    );

    const user = userEvent.setup();
    render(<ImportPage />);

    await user.click(
      await screen.findByRole("button", { name: "Stop import" }),
    );

    expect(
      await screen.findByText("3 series added · 97 series stopped"),
    ).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Stop import" })).toBeNull();
  });

  it("drops the scan list when another tab already queued it", async () => {
    let refused = false;
    server.use(
      http.get("/api/import/library", () =>
        libraryImport({ waiting: refused ? 1 : 0 }),
      ),
      http.get("/api/import/comic/progress", () =>
        HttpResponse.json({
          status: "completed",
          progress: {},
          scan_id: refused ? null : "scan-1",
          results: refused
            ? null
            : [
                {
                  series_name: "Saga",
                  file_count: 2,
                  matched: true,
                  match: { comicid: "1", name: "Saga", year: "2012" },
                },
              ],
        }),
      ),
      http.post("/api/import/comic/confirm", () => {
        refused = true;
        return HttpResponse.json(
          { detail: "Scan results have changed" },
          { status: 409 },
        );
      }),
    );

    const user = userEvent.setup();
    render(<ImportPage />);
    await user.click(
      await screen.findByRole("button", { name: "Import Selected (1)" }),
    );

    expect(await screen.findByText(/1 series left/)).toBeTruthy();
    expect(
      screen.queryByRole("button", { name: "Import Selected (1)" }),
    ).toBeNull();
  });

  it("puts pending review before sources and scans when imports exist", async () => {
    server.use(
      http.get("/api/import", () =>
        HttpResponse.json({
          imports: [makeGroup()],
          pagination: { total: 1, limit: 50, offset: 0, has_more: false },
          summary: { group_count: 1, file_count: 2 },
        }),
      ),
    );

    render(<ImportPage />);

    await waitFor(() => {
      expect(screen.getAllByText("Manga A").length).toBeGreaterThan(0);
    });

    expect(
      screen.getAllByText(/1 group · 2 files awaiting review/).length,
    ).toBeGreaterThan(0);

    const pendingHeader = screen.getByText("Files awaiting review");
    const sourcesHeader = screen.getByText("Sources and scans");
    expect(
      pendingHeader.compareDocumentPosition(sourcesHeader) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
  });

  it("shows scan action in the empty pending state when inbox is configured", async () => {
    server.use(
      http.get("/api/config", () =>
        HttpResponse.json({
          comic_dir: "/comics",
          import_dir: "/imports",
          api_enabled: true,
        }),
      ),
    );

    render(<ImportPage />);

    await waitFor(() => {
      expect(screen.getByText("No pending imports")).toBeTruthy();
    });
    expect(screen.getByRole("button", { name: "Scan inbox now" })).toBeTruthy();
    expect(screen.getByText("Sources and scans")).toBeTruthy();
  });

  it("goes back to a page with groups when the last page is empty", async () => {
    const total = { value: 101 };
    server.use(
      http.get("/api/import", ({ request }) => {
        const offset = Number(new URL(request.url).searchParams.get("offset"));
        const page = offset / 50 + 1;
        return HttpResponse.json({
          imports:
            offset < total.value
              ? [
                  makeGroup({
                    DynamicName: `folder:page-${page}`,
                    ComicName: `Series of page ${page}`,
                  }),
                ]
              : [],
          pagination: {
            total: total.value,
            limit: 50,
            offset,
            has_more: offset + 50 < total.value,
          },
          summary: { group_count: total.value, file_count: total.value },
        });
      }),
    );
    const user = userEvent.setup();
    const queryClient = createTestQueryClient();
    render(<ImportPage />, { queryClient });
    await screen.findAllByText("Series of page 1");
    await user.click(screen.getByRole("button", { name: /next/i }));
    await screen.findAllByText("Series of page 2");
    await user.click(screen.getByRole("button", { name: /next/i }));
    await screen.findAllByText("Series of page 3");

    // Its only group was ignored.
    total.value = 100;
    await queryClient.invalidateQueries({ queryKey: ["importPending"] });

    expect(
      (await screen.findAllByText("Series of page 2")).length,
    ).toBeGreaterThan(0);
    expect(screen.queryByText("No pending imports")).toBeNull();
  });

  it("does not show zero pending counts when pending imports fail to load", async () => {
    server.use(
      http.get("/api/import", () =>
        HttpResponse.json({ error: "Unable to load" }, { status: 500 }),
      ),
    );

    render(<ImportPage />);

    await waitFor(() => {
      expect(
        screen.getAllByText("Unable to load pending imports").length,
      ).toBeGreaterThan(0);
    });
    expect(screen.queryByText(/0 groups · 0 files awaiting review/)).toBeNull();
    expect(
      screen.getByText("Resolve the loading error before reviewing imports."),
    ).toBeTruthy();
  });

  it("keeps Tab inside MatchModal and returns focus to the matching row on Escape", async () => {
    server.use(
      http.get("/api/import", () =>
        HttpResponse.json({
          imports: [
            makeGroup(),
            makeGroup({
              DynamicName: "folder:manga-b",
              ComicName: "Manga B",
              files: [
                makeFile({
                  impID: "imp-3",
                  ComicFilename: "chapter 1.cbz",
                  ComicLocation: "/imports/Manga B/chapter 1.cbz",
                }),
              ],
              FileCount: 1,
            }),
          ],
          pagination: { total: 2, limit: 50, offset: 0, has_more: false },
          summary: { group_count: 2, file_count: 3 },
        }),
      ),
    );

    const user = userEvent.setup();
    render(<ImportPage />);

    await user.click(await screen.findByText("Manga B"));
    const panel = await screen.findByRole("complementary", {
      name: "Pick a series for Manga B",
    });
    await user.click(
      await within(panel).findByRole("button", {
        name: "Search for a different series",
      }),
    );

    const dialog = await screen.findByRole("dialog", { name: "Match Import" });
    for (let i = 0; i < 20; i += 1) {
      await user.tab();
      expect(dialog.contains(document.activeElement)).toBe(true);
    }

    await user.keyboard("{Escape}");
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).toBeNull();
    });
    await waitFor(() => {
      expect(document.activeElement).toBe(
        screen.getByRole("button", { name: "Search for a different series" }),
      );
    });
  });
});
