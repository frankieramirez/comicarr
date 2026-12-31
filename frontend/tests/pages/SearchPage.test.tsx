import { afterEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { focusManager, QueryClient } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor, within } from "../test-utils";
import { Link } from "react-router-dom";
import {
  acceptSeriesAdd,
  refuseSeriesAdd,
  SEEN_MS,
  settleSeriesAdd,
  startSeriesAdd,
} from "@/lib/seriesAdds";
import SearchPage from "@/pages/SearchPage";
import { http, HttpResponse } from "msw";
import { addEvent } from "../addEvent";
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
    // A series already in the library links to it on the card too.
    expect(
      screen.getByRole("link", { name: "Open Spider-Man: Miles Morales" }),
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
    expect(screen.queryByText(/^Searched /)).toBeNull();
  });
});

describe("SearchPage provider note", () => {
  it.each([
    ["comic", "comics", "comicvine", "Searched ComicVine"],
    ["comic", "comics", "metron", "Searched Metron"],
    ["manga", "manga", "myanimelist", "Searched MyAnimeList"],
  ])(
    "names the provider asked for %s: %s %s",
    async (type, path, searched, note) => {
      server.use(
        http.post(`/api/search/${path}`, () =>
          HttpResponse.json({
            results: [{ comicid: "1", name: "Example Series", issues: "4" }],
            pagination: { total: 1, limit: 20, offset: 0, returned: 1 },
            searched,
          }),
        ),
        http.get("/api/config", () =>
          HttpResponse.json({
            comicvine_enabled: true,
            comicvine_api_set: true,
            mangadex_enabled: true,
          }),
        ),
      );
      render(<SearchPage />, {
        useMemoryRouter: true,
        route: `/search?q=example&type=${type}`,
      });

      expect(await screen.findByText(note)).toBeTruthy();
    },
  );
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

describe("SearchPage search box", () => {
  it("shows the search that the sidebar starts while the page is open", async () => {
    const user = userEvent.setup();
    render(
      <>
        <Link to="/search?q=batman&type=comic">Sidebar search</Link>
        <SearchPage />
      </>,
      { useMemoryRouter: true, route: "/search?q=spider&type=comic" },
    );
    const box = screen.getByRole("textbox") as HTMLInputElement;
    expect(box.value).toBe("spider");
    await user.type(box, " man");
    expect(box.value).toBe("spider man");

    await user.click(screen.getByRole("link", { name: "Sidebar search" }));

    await waitFor(() => expect(box.value).toBe("batman"));
  });
});

describe("SearchPage sorting by year or issue count", () => {
  const route = "/search?q=example&type=comic&sort=year_desc";
  const rows = (names: string[]) =>
    names.map((name) => ({
      comicid: name.length + name,
      name,
      comicyear: "2024",
      publisher: "Example House",
      issues: "4",
    }));
  const reading = (read: number, names: string[], error?: string) => ({
    results: rows(names),
    pagination: { total: 240, limit: 20, offset: 0, returned: names.length },
    sorting: { read, total: 240, error },
  });
  const whole = (names: string[]) => ({
    results: rows(names),
    pagination: { total: 238, limit: 20, offset: 0, returned: names.length },
  });
  const shown = () =>
    screen.queryAllByText(/^(Alpha|Beta|Gamma)$/).map((e) => e.textContent);
  const pager = () => screen.queryByRole("navigation", { name: "Pagination" });

  /** Gives the answers one by one, each when the test asks for it. */
  function answers() {
    const asked: unknown[] = [];
    const waiting: ((body: object) => void)[] = [];
    server.use(
      http.post("/api/search/comics", async ({ request }) => {
        asked.push(((await request.json()) as { sort?: string }).sort);
        const body = await new Promise<object>((resolve) =>
          waiting.push(resolve),
        );
        return body instanceof Response
          ? body
          : HttpResponse.json(body as Record<string, unknown>);
      }),
    );
    const answer = async (body: object) => {
      await waitFor(() => expect(waiting.length).toBe(1), { timeout: 3000 });
      waiting.shift()!(body);
    };
    return { asked, answer };
  }

  it("shows the best rows so far at once and follows until all are read", async () => {
    const { asked, answer } = answers();
    render(<SearchPage />, { useMemoryRouter: true, route });

    await answer(reading(20, ["Beta", "Alpha"]));
    expect(
      await screen.findByText(
        "Sorted among the 20 of 240 results read so far.",
      ),
    ).toBeTruthy();
    expect(shown()).toEqual(["Beta", "Alpha"]);
    // Nothing that claims an order or a count over all the results.
    expect(pager()).toBeNull();
    expect(screen.queryByText(/^\d+ results/)).toBeNull();
    for (const count of screen.getAllByText(/^(240|1–2 of 240)$/)) {
      expect(count.className).toContain("invisible");
    }

    await answer(reading(120, ["Gamma", "Beta"]));
    await waitFor(() => expect(shown()).toEqual(["Gamma", "Beta"]));
    expect(screen.queryByRole("button", { name: "Update list" })).toBeNull();

    await answer(whole(["Gamma", "Beta"]));
    expect(await screen.findByText("238 results")).toBeTruthy();
    expect(document.querySelector(".invisible")).toBeNull();
    expect(screen.queryByText(/Sorted among|All results are read/)).toBeNull();
    expect(pager()).toBeTruthy();
    await new Promise((resolve) => setTimeout(resolve, 400));
    expect(asked).toEqual(Array(3).fill("start_year:desc"));
  });

  it.each([
    ["pointed at", (list: Element) => fireEvent.pointerMove(list)],
    ["tapped", (list: Element) => fireEvent.pointerDown(list)],
    ["scrolled", (list: Element) => fireEvent.scroll(list)],
    ["tabbed into", (list: Element) => fireEvent.focus(list)],
  ])("keeps the rows of a list that is %s", async (_how, touch) => {
    const { answer } = answers();
    render(<SearchPage />, { useMemoryRouter: true, route });
    await answer(reading(20, ["Beta", "Alpha"]));
    const list = (await screen.findByText("Alpha")).closest(".overflow-auto")!;
    touch(list);

    await answer(reading(120, ["Gamma", "Beta"]));
    const update = await screen.findByRole("button", { name: "Update list" });
    touch(list);
    expect(shown()).toEqual(["Beta", "Alpha"]);
    expect(screen.getByText(/Sorted among the 20 of 240/)).toBeTruthy();
    await userEvent.click(update);
    expect(shown()).toEqual(["Gamma", "Beta"]);
    expect(screen.getByText(/Sorted among the 120 of 240/)).toBeTruthy();
    expect(document.activeElement).toBe(list);
    expect(list.getAttribute("tabindex")).toBe("-1");

    touch(list);
    await answer(whole(["Gamma", "Alpha"]));
    await screen.findByRole("button", { name: "Show them in order" });
    expect(screen.getByRole("status").textContent).toBe(
      "All results are read.",
    );
    expect(shown()).toEqual(["Gamma", "Beta"]);
    expect(pager()).toBeNull();
    await userEvent.click(
      screen.getByRole("button", { name: "Show them in order" }),
    );
    expect(shown()).toEqual(["Gamma", "Alpha"]);
    expect(pager()).toBeTruthy();
  });

  it("keeps a series that was just added as it is when the same rows come again", async () => {
    const { answer } = answers();
    render(<SearchPage />, { useMemoryRouter: true, route });
    await answer(reading(20, ["Beta", "Alpha"]));
    fireEvent.pointerDown(await screen.findByText("Alpha"));

    const added = whole(["Beta", "Alpha"]);
    added.results = added.results.map((row) => ({ ...row, in_library: true }));
    await answer(added);
    expect(await screen.findByText("238 results")).toBeTruthy();
    expect(screen.queryByRole("button", { name: /Show them/ })).toBeNull();
    expect(screen.queryByText(/In library/i)).toBeNull();
  });

  it("keeps a running add when the list is updated", async () => {
    const { answer } = answers();
    server.use(
      http.post("/api/search/add", () =>
        HttpResponse.json({ success: true, comicid: "5Alpha" }),
      ),
    );
    render(<SearchPage />, { useMemoryRouter: true, route });
    await answer(reading(20, ["Beta", "Alpha"]));
    await userEvent.click(
      await screen.findByRole("button", { name: "Add Alpha" }),
    );
    await answer(whole(["Alpha", "Gamma"]));
    await userEvent.click(
      await screen.findByRole("button", { name: "Show them in order" }),
    );
    expect(shown()).toEqual(["Alpha", "Gamma"]);
    expect(screen.getByRole("button", { name: "Adding Alpha" })).toBeTruthy();
    act(() => {
      settleSeriesAdd(addEvent("5Alpha", "succeeded"));
    });
    expect(screen.getByRole("link", { name: "Open Alpha" })).toBeTruthy();
  });

  it("shows what the server says about a failed add on the next visit", async () => {
    const { answer } = answers();
    const listed = whole(["Alpha"]);
    listed.results = listed.results.map((row) => ({
      ...row,
      in_library: true,
    }));
    // It failed after the page was left.
    refuseSeriesAdd("5Alpha", startSeriesAdd("5Alpha", "Alpha"));
    render(<SearchPage />, { useMemoryRouter: true, route });
    await answer(listed);
    expect(
      await screen.findByRole("link", { name: "Open Alpha" }),
    ).toBeTruthy();
  });

  it.each([
    ["was deleted elsewhere", SEEN_MS, "missing", "Add Alpha"],
    ["is there after all", SEEN_MS, "added", "Open Alpha"],
    ["was only just added", SEEN_MS - 1, "missing", "Open Alpha"],
  ])(
    "looks up a series the search misses in the library: it %s",
    async (_, later, status, name) => {
      const urls: string[] = [];
      server.use(
        http.get("/api/series/:id/add-status", ({ request }) => {
          urls.push(new URL(request.url).pathname);
          return HttpResponse.json({
            status: urls.length > 1 ? status : "added",
          });
        }),
      );
      const { answer } = answers();
      const now = Date.now();
      const clock = vi.spyOn(Date, "now").mockReturnValue(now);
      // A Metron result has another ID in the library.
      const attempt = startSeriesAdd("5Alpha", "Alpha");
      await acceptSeriesAdd("5Alpha", attempt, "77");
      settleSeriesAdd(addEvent("77", "succeeded"));
      clock.mockReturnValue(now + later);
      render(<SearchPage />, { useMemoryRouter: true, route });
      await answer(whole(["Alpha"]));
      await act(() => new Promise((resolve) => setTimeout(resolve, 50)));
      expect(screen.getByLabelText(name)).toBeTruthy();
      expect(urls).toEqual(
        Array(later < SEEN_MS ? 1 : 2).fill("/api/series/77/add-status"),
      );
      clock.mockRestore();
    },
  );

  it("forgets the kept rows when another sort is chosen", async () => {
    const { answer } = answers();
    render(<SearchPage />, { useMemoryRouter: true, route });
    await answer(reading(20, ["Beta", "Alpha"]));
    fireEvent.pointerMove(await screen.findByText("Alpha"));
    await answer(whole(["Gamma", "Beta"]));
    await screen.findByRole("button", { name: "Show them in order" });

    const choose = async (name: string) => {
      await userEvent.click(
        screen.getByRole("combobox", { name: "Sort results" }),
      );
      await userEvent.click(await screen.findByRole("option", { name }));
    };
    await choose("Year (Oldest)");
    await answer(whole(["Alpha"]));
    await waitFor(() => expect(shown()).toEqual(["Alpha"]));
    await choose("Year (Newest)");
    await answer(whole(["Gamma", "Beta"]));
    await waitFor(() => expect(shown()).toEqual(["Gamma", "Beta"]));
    expect(screen.queryByText("All results are read.")).toBeNull();
  });

  it.each([
    [
      "Comic Vine",
      HttpResponse.json(
        reading(20, ["Beta", "Alpha"], "Comic Vine did not answer."),
      ),
      "Comic Vine did not answer.",
    ],
    [
      "Comicarr",
      HttpResponse.json({ detail: "Bad gateway" }, { status: 502 }),
      "Bad gateway",
    ],
  ])(
    "keeps the rows and stops asking when %s fails",
    async (_who, failed, reason) => {
      const { asked, answer } = answers();
      render(<SearchPage />, { useMemoryRouter: true, route });
      await answer(reading(20, ["Beta", "Alpha"]));
      await answer(failed);

      const note = `Sorted among the 20 of 240 results that were read. ${reason}`;
      await waitFor(() =>
        expect(screen.getByRole("status").textContent).toBe(note),
      );
      expect(screen.getAllByText(note).length).toBe(2);
      expect(shown()).toEqual(["Beta", "Alpha"]);
      expect(pager()).toBeNull();
      await new Promise((resolve) => setTimeout(resolve, 400));
      expect(asked.length).toBe(2);
    },
  );

  it("doesn't say there are no results while it is still reading", async () => {
    const { answer } = answers();
    render(<SearchPage />, { useMemoryRouter: true, route });
    await answer(reading(20, []));
    expect(await screen.findByText(/Sorted among the 20/)).toBeTruthy();
    expect(screen.queryByText(/No results for/)).toBeNull();
    // There is nothing to keep yet.
    fireEvent.pointerMove(document.querySelector(".overflow-auto.flex-1")!);
    await answer(reading(120, ["Gamma"]));
    expect(await screen.findByText("Gamma")).toBeTruthy();
    await answer(whole([]));
    expect(await screen.findByText(/No results for/)).toBeTruthy();
  });

  it("keeps asking in a tab that is in the background", async () => {
    const { answer } = answers();
    focusManager.setFocused(false);
    try {
      render(<SearchPage />, { useMemoryRouter: true, route });
      await answer(reading(20, ["Beta"]));
      await answer(whole(["Gamma"]));
      expect(await screen.findByText("Gamma")).toBeTruthy();
    } finally {
      focusManager.setFocused(undefined);
    }
  });
});

describe("SearchPage sorting by relevance", () => {
  const rows = (names: string[]) =>
    names.map((name) => ({
      comicid: name,
      name,
      comicyear: "2024",
      publisher: "Example House",
      issues: "4",
    }));
  const first = {
    results: rows(["Beta", "Alpha"]),
    pagination: { total: 702, limit: 20, offset: 0, returned: 22 },
    looked_through: 100,
  };
  const further = {
    ...first,
    results: rows(["Gamma", "Beta", "Alpha"]),
    looked_through: 300,
  };
  const shown = () =>
    screen.queryAllByText(/^(Alpha|Beta|Gamma)$/).map((e) => e.textContent);
  const button = () =>
    screen.findByRole("button", { name: "Look in more results" });

  /** The first answer at once, that to the button when the test gives it. */
  function openSearch(firstAnswer: object = first, queryClient?: QueryClient) {
    const asked: { read?: number; offset?: number }[] = [];
    let give: (body: object, status?: number) => void = () => {};
    server.use(
      http.post("/api/search/comics", async ({ request }) => {
        const body = (await request.json()) as { read?: number };
        asked.push(body);
        if (!body.read) return HttpResponse.json(firstAnswer as typeof first);
        return new Promise<HttpResponse<Record<string, unknown>>>((resolve) => {
          give = (answer, status = 200) =>
            resolve(
              HttpResponse.json(answer as Record<string, unknown>, { status }),
            );
        });
      }),
    );
    const { unmount } = render(<SearchPage />, {
      queryClient,
      useMemoryRouter: true,
      route: "/search?q=example&type=comic",
    });
    return {
      asked,
      unmount,
      give: (body: object, status?: number) => give(body, status),
    };
  }

  it("neither asks for more nor moves a row until the button is pressed", async () => {
    const { asked, give } = openSearch();
    await button();
    await new Promise((resolve) => setTimeout(resolve, 400));
    expect(asked).toHaveLength(1);
    expect(
      screen.getByText(
        'Looked for series called "example" in 100 of 702 results.',
      ),
    ).toBeTruthy();
    // The pages are numbered as ComicVine has them, whatever comes on top.
    expect(screen.getAllByText("1–20 of 702").length).toBeGreaterThan(0);
    const pager = screen.getByRole("navigation", { name: "Pagination" });

    await userEvent.click(await button());
    await userEvent.click(screen.getByRole("button", { name: "Looking…" }));
    await waitFor(() => expect(asked).toHaveLength(2));
    expect(asked[1]).toMatchObject({ read: 300, offset: 0, sort: "relevance" });
    expect(shown()).toEqual(["Beta", "Alpha"]);
    expect(pager.isConnected).toBe(true);

    give(further);
    await waitFor(() => expect(shown()).toEqual(["Gamma", "Beta", "Alpha"]));
    expect(screen.getByText(/in 300 of 702 results/)).toBeTruthy();
    expect(pager.isConnected).toBe(true);
    await userEvent.click(await button());
    await waitFor(() => expect(asked[2]).toMatchObject({ read: 500 }));
  });

  it.each([
    ["pointed at", (list: Element) => fireEvent.pointerMove(list)],
    ["tapped", (list: Element) => fireEvent.pointerDown(list)],
    ["scrolled", (list: Element) => fireEvent.scroll(list)],
    ["tabbed into", (list: Element) => fireEvent.focus(list)],
  ])(
    "keeps the rows of a list that is %s while it looks",
    async (_how, touch) => {
      const { asked, give } = openSearch();
      await userEvent.click(await button());
      await waitFor(() => expect(asked).toHaveLength(2));
      touch(screen.getByText("Alpha").closest(".overflow-auto")!);
      give(further);
      const show = await screen.findByRole("button", {
        name: "Show them in order",
      });
      expect(screen.getAllByText("A better order is ready.").length).toBe(2);
      expect(shown()).toEqual(["Beta", "Alpha"]);
      expect(
        screen.getByRole("navigation", { name: "Pagination" }),
      ).toBeTruthy();
      await userEvent.click(show);
      expect(shown()).toEqual(["Gamma", "Beta", "Alpha"]);
    },
  );

  it("keeps the rows of a list that was scrolled before", async () => {
    const { asked, give } = openSearch();
    const list = (await screen.findByText("Alpha")).closest(".overflow-auto")!;
    list.scrollTop = 80;
    await userEvent.click(await button());
    await waitFor(() => expect(asked).toHaveLength(2));
    give(further);
    await userEvent.click(
      await screen.findByRole("button", { name: "Show them in order" }),
    );
    expect(shown()).toEqual(["Gamma", "Beta", "Alpha"]);
    expect(list.scrollTop).toBe(0);
  });

  it("is as long as it was after a look at another page", async () => {
    const queryClient = new QueryClient();
    const { asked, give, unmount } = openSearch(first, queryClient);
    await userEvent.click(await button());
    await waitFor(() => expect(asked).toHaveLength(2));
    give(further);
    await screen.findByText("Gamma");
    unmount();
    const later = Date.now() + 60 * 60 * 1000;
    const clock = vi.spyOn(Date, "now").mockReturnValue(later);
    try {
      const again = openSearch(first, queryClient);
      await new Promise((resolve) => setTimeout(resolve, 200));
      expect(again.asked).toHaveLength(0);
      expect(shown()).toEqual(["Gamma", "Beta", "Alpha"]);
    } finally {
      clock.mockRestore();
      queryClient.clear();
    }
  });

  it("keeps rows, pager and button when looking further fails", async () => {
    const { asked, give } = openSearch();
    await userEvent.click(await button());
    await waitFor(() => expect(asked).toHaveLength(2));
    give({ detail: "The limit is used up." }, 400);
    expect((await screen.findAllByText("The limit is used up.")).length).toBe(
      2,
    );
    expect(shown()).toEqual(["Beta", "Alpha"]);
    expect(screen.getByRole("navigation", { name: "Pagination" })).toBeTruthy();
    expect(await button()).toBeTruthy();
    expect(asked).toHaveLength(2);
  });

  it("has no button when every result was looked through", async () => {
    openSearch({ ...first, looked_through: undefined });
    await screen.findByText("Alpha");
    expect(
      screen.queryByRole("button", { name: "Look in more results" }),
    ).toBeNull();
    expect(screen.getAllByText("1–20 of 702").length).toBeGreaterThan(0);
  });

  it("says what it searched for instead", async () => {
    openSearch({ ...first, loosened: { name: "sample" } });
    const note = 'Nothing found for "example". Showing results for "sample".';
    expect((await screen.findAllByText(note)).length).toBe(2);
    expect(screen.getByText(/Looked for series called "sample"/)).toBeTruthy();
    expect(shown()).toEqual(["Beta", "Alpha"]);
  });
});
