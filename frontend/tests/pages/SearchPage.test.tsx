import { afterEach, describe, expect, it } from "vitest";
import userEvent from "@testing-library/user-event";
import { render, screen, waitFor, within } from "../test-utils";
import SearchPage from "@/pages/SearchPage";
import { http, HttpResponse } from "msw";
import { server } from "../mocks/server";

const SEARCH_VIEW_KEY = "comicarr-search-view";

describe("SearchPage result views", () => {
  afterEach(() => {
    localStorage.removeItem(SEARCH_VIEW_KEY);
  });

  it.each(["4050-12345", "https://metron.cloud/series/99/"])(
    "shows accurate header and footer counts for exact lookup %s",
    async (query) => {
      server.use(
        http.post("/api/search/comics", async ({ request }) => {
          expect(await request.json()).toMatchObject({
            name: query,
            limit: 20,
            offset: 0,
          });
          return HttpResponse.json({
            results: [
              {
                comicid: query.startsWith("4050-") ? "12345" : "metron-99",
                name: "Exact lookup volume",
                comicyear: "2024",
                publisher: "Marvel",
                issues: "4",
              },
            ],
            pagination: { total: 1, limit: 20, offset: 0, returned: 1 },
          });
        }),
      );
      render(<SearchPage />, {
        useMemoryRouter: true,
        route: `/search?q=${encodeURIComponent(query)}&type=comic`,
      });

      expect(await screen.findByText("Exact lookup volume")).toBeTruthy();
      expect(screen.getByText(`1 result for "${query}"`)).toBeTruthy();
      expect(screen.getAllByText("1–1 of 1")).toHaveLength(2);
      expect(screen.queryByText("no rows")).toBeNull();
      expect(
        screen.queryByRole("navigation", { name: "Pagination" }),
      ).toBeNull();
    },
  );

  it("shows results as a list by default", async () => {
    render(<SearchPage />, {
      useMemoryRouter: true,
      route: "/search?q=spider&type=comic",
    });

    expect(await screen.findByText("Amazing Spider-Man")).toBeTruthy();
    expect(screen.queryAllByTestId("search-result-card")).toHaveLength(0);
    expect(
      screen
        .getByRole("button", { name: "List view" })
        .getAttribute("aria-pressed"),
    ).toBe("true");
  });

  it("switches to cover cards and remembers the choice", async () => {
    const user = userEvent.setup();
    render(<SearchPage />, {
      useMemoryRouter: true,
      route: "/search?q=spider&type=comic",
    });

    await screen.findByText("Amazing Spider-Man");
    await user.click(screen.getByRole("button", { name: "Grid view" }));

    const cards = await screen.findAllByTestId("search-result-card");
    expect(cards).toHaveLength(2);
    expect(
      screen.getByRole("img", { name: "Amazing Spider-Man" }),
    ).toBeTruthy();
    expect(
      screen.getByRole("button", { name: "Add Amazing Spider-Man" }),
    ).toBeTruthy();
    // A series already in the library keeps its added state on the card.
    expect(
      screen.getByRole("button", { name: "Spider-Man: Miles Morales added" }),
    ).toBeTruthy();
    expect(localStorage.getItem(SEARCH_VIEW_KEY)).toBe("grid");
  });

  it("opens in grid view when the saved preference is grid", async () => {
    localStorage.setItem(SEARCH_VIEW_KEY, "grid");
    render(<SearchPage />, {
      useMemoryRouter: true,
      route: "/search?q=spider&type=comic",
    });

    expect(await screen.findAllByTestId("search-result-card")).toHaveLength(2);
  });

  it("lets the URL override the saved preference", async () => {
    localStorage.setItem(SEARCH_VIEW_KEY, "grid");
    render(<SearchPage />, {
      useMemoryRouter: true,
      route: "/search?q=spider&type=comic&view=list",
    });

    await screen.findByText("Amazing Spider-Man");
    expect(screen.queryAllByTestId("search-result-card")).toHaveLength(0);
  });

  it("sends a missing Comic Vine key to Sources and keys and claims no search", async () => {
    server.use(
      http.get("/api/config", () =>
        HttpResponse.json({
          comicvine_enabled: true,
          comicvine_api_set: false,
        }),
      ),
      http.post("/api/search/comics", () =>
        HttpResponse.json(
          { detail: "Comic Vine API key is not set" },
          { status: 400 },
        ),
      ),
    );
    render(<SearchPage />, {
      useMemoryRouter: true,
      route: "/search?q=spider&type=comic",
    });

    expect(await screen.findByText("Comic Vine API key required")).toBeTruthy();
    expect(
      screen.getByText(
        "Add a Comic Vine API key in Settings → Sources and keys to search comics.",
      ),
    ).toBeTruthy();
    expect(
      screen
        .getByRole("link", { name: "Open Sources and keys" })
        .getAttribute("href"),
    ).toBe("/settings?section=api");
    expect(screen.queryByText("Searched ComicVine and Metron")).toBeNull();
  });
});

describe("SearchPage page size", () => {
  /** Answers every comic and manga search with one row and records its body. */
  function recordSearches(total: number, emptyOffsets: number[] = []) {
    const requests: Record<string, unknown>[] = [];
    const answer = async ({ request }: { request: Request }) => {
      const body = (await request.json()) as Record<string, unknown>;
      requests.push(body);
      const results = emptyOffsets.includes(body.offset as number)
        ? []
        : [{ comicid: "1", name: "Example Series", issues: "4" }];
      return HttpResponse.json({
        results,
        pagination: {
          total,
          limit: body.limit,
          offset: body.offset,
          returned: results.length,
        },
      });
    };
    server.use(
      http.post("/api/search/comics", answer),
      http.post("/api/search/manga", answer),
      http.get("/api/config", () =>
        HttpResponse.json({
          comicvine_enabled: true,
          comicvine_api_set: true,
          mangadex_enabled: true,
        }),
      ),
    );
    return requests;
  }

  function openSearch(params: string) {
    render(<SearchPage />, {
      useMemoryRouter: true,
      route: `/search?q=example&type=comic${params}`,
    });
  }

  it("reads the page size from the URL", async () => {
    const requests = recordSearches(120);
    openSearch("&size=50&page=2");

    await screen.findByText("Example Series");
    expect(requests).toHaveLength(1);
    expect(requests[0]).toMatchObject({ limit: 50, offset: 50 });
    expect(screen.getByText("page 2 of 3")).toBeTruthy();
  });

  it.each(["0", "1000", "abc", "50abc", ""])(
    "falls back to 20 for size=%s",
    async (size) => {
      const requests = recordSearches(120);
      openSearch(`&size=${size}`);

      await screen.findByText("Example Series");
      expect(requests[0]).toMatchObject({ limit: 20, offset: 0 });
    },
  );

  it("starts again from page 1 when the size changes", async () => {
    const user = userEvent.setup();
    const requests = recordSearches(120);
    openSearch("&page=3");

    await screen.findByText("Example Series");
    const sizes = screen.getByRole("group", { name: "Rows per page" });
    const active = within(sizes).getByRole("button", { name: "20" });
    expect(active.getAttribute("aria-pressed")).toBe("true");

    // The active size leaves the page alone.
    await user.click(active);
    expect(screen.getByText("page 3 of 6")).toBeTruthy();

    await user.click(within(sizes).getByRole("button", { name: "50" }));
    expect(await screen.findByText("page 1 of 3")).toBeTruthy();
    expect(requests).toHaveLength(2);
    expect(requests[1]).toMatchObject({ limit: 50, offset: 0 });
  });

  it.each(["comic", "manga"])(
    "loads the new size when already on page 1 of a %s search",
    async (type) => {
      const user = userEvent.setup();
      const requests = recordSearches(120);
      render(<SearchPage />, {
        useMemoryRouter: true,
        route: `/search?q=example&type=${type}`,
      });

      await screen.findByText("Example Series");
      await user.click(screen.getByRole("button", { name: "100" }));
      await waitFor(() => expect(requests).toHaveLength(2));
      expect(requests[1]).toMatchObject({ limit: 100, offset: 0 });
    },
  );

  it("offers the sizes when the results fit on one page", async () => {
    recordSearches(1);
    openSearch("&size=100");

    expect(
      await screen.findByRole("group", { name: "Rows per page" }),
    ).toBeTruthy();
    expect(screen.queryByRole("navigation", { name: "Pagination" })).toBeNull();
  });

  it("can move on from a page whose results were all filtered out", async () => {
    const user = userEvent.setup();
    const requests = recordSearches(51, [0]);
    openSearch("&size=50");

    const next = await screen.findByRole("button", { name: "Next page" });
    // Header and footer.
    expect(screen.getAllByText("0–0 of 51")).toHaveLength(2);
    await user.click(next);

    expect(await screen.findByText("Example Series")).toBeTruthy();
    expect(requests[1]).toMatchObject({ limit: 50, offset: 50 });
  });

  it.each([
    ["an empty last page", 2, 50],
    ["a page far past the end", 99, 50],
  ])("can go back from %s", async (_name, page, total) => {
    const user = userEvent.setup();
    const requests = recordSearches(total, [(page - 1) * 50]);
    openSearch(`&size=50&page=${page}`);

    expect(await screen.findByText(`page ${page} of ${page}`)).toBeTruthy();
    await user.click(screen.getByRole("button", { name: "Previous page" }));

    expect(await screen.findByText("Example Series")).toBeTruthy();
    expect(requests[1]).toMatchObject({ limit: 50, offset: 0 });
  });

  it("shows no pager when nothing matches", async () => {
    recordSearches(0, [0]);
    openSearch("");

    expect(await screen.findByText(/No results for/)).toBeTruthy();
    expect(screen.queryByRole("navigation", { name: "Pagination" })).toBeNull();
    expect(screen.queryByRole("group", { name: "Rows per page" })).toBeNull();
  });

  it("keeps the size for a new search and for manga", async () => {
    const user = userEvent.setup();
    const requests = recordSearches(120);
    openSearch("&size=50");

    await screen.findByText("Example Series");
    const box = screen.getByRole("textbox");
    await user.clear(box);
    await user.type(box, "another{Enter}");
    await waitFor(() => expect(requests).toHaveLength(2));
    expect(requests[1]).toMatchObject({ name: "another", limit: 50 });

    await user.click(await screen.findByRole("button", { name: /manga/i }));
    await waitFor(() => expect(requests).toHaveLength(3));
    expect(requests[2]).toMatchObject({ name: "another", limit: 50 });
  });
});
