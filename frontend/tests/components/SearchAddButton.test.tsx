import { describe, expect, it } from "vitest";
import { act, fireEvent, renderHook, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { Route, Routes } from "react-router-dom";
import { addEvent } from "../addEvent";
import { server } from "../mocks/server";
import { createMinimalProviders, render, screen } from "../test-utils";
import { useBulkDeleteSeries, useDeleteSeries } from "@/hooks/useSeries";
import SearchAddButton from "@/components/search/SearchAddButton";
import {
  checkSeriesAdds,
  forgetSeriesAdds,
  mayOpenSeries,
  moveOn,
  noteToldFailure,
  settleSeriesAdd,
  startSearchVisit,
  startSeriesAdd,
} from "@/lib/seriesAdds";
import type { SearchResult } from "@/types";

const wizard = {
  comicid: "18692",
  id: "18692",
  name: "Wizard",
} as SearchResult;

const gargoyles = {
  id: "2045",
  comicid: "2045",
  name: "Gargoyles",
} as SearchResult;

/** The server's report about an add. Returns the add when it has just failed. */
function report(
  comicid: string,
  status: "started" | "succeeded" | "failed" = "succeeded",
) {
  let failed: ReturnType<typeof settleSeriesAdd>["failed"];
  act(() => {
    ({ failed } = settleSeriesAdd(addEvent(comicid, status)));
  });
  return failed;
}

/** What the server answers when it is asked for an add. */
function serveStatus(comicid: string, answer: object | (() => object)) {
  server.use(
    http.get(`/api/series/${comicid}/add-status`, () =>
      HttpResponse.json(typeof answer === "function" ? answer() : answer),
    ),
  );
}

const reconnect = (onFailed = () => {}) =>
  act(async () => {
    checkSeriesAdds(onFailed);
    await new Promise((resolve) => setTimeout(resolve, 50));
  });

async function addWizard() {
  server.use(
    http.post("/api/search/add", async ({ request }) => {
      const { id } = (await request.json()) as { id: string };
      return HttpResponse.json({ success: true, comicid: id });
    }),
  );
  const user = userEvent.setup();
  render(
    <Routes>
      <Route
        path="/"
        element={
          <>
            <div data-search-result data-testid="own result">
              <SearchAddButton comic={wizard} contentType="comic" />
            </div>
            <div data-search-result data-testid="other result">
              <SearchAddButton comic={gargoyles} contentType="comic" />
            </div>
          </>
        }
      />
      <Route path="/library/:comicId" element={<p>series page</p>} />
    </Routes>,
    { useMemoryRouter: true },
  );
  await user.click(screen.getByRole("button", { name: "Add Wizard" }));
  await screen.findByText("Adding comic...");
  return user;
}

describe("SearchAddButton", () => {
  it("opens the series page once it has something to show", async () => {
    await addWizard();
    report("5", "started");
    expect(screen.queryByText("series page")).toBeNull();

    report("18692", "started");

    expect(await screen.findByText("series page")).toBeTruthy();
    // Its failure is still told: useServerEvents does that for any page.
    expect(report("18692", "failed")?.name).toBe("Wizard");
  });

  it.each([
    ["clicks", () => fireEvent.pointerDown(document.body)],
    ["types", () => fireEvent.keyDown(document.body, { key: "a" })],
    ["scrolls", () => fireEvent.wheel(screen.getByTestId("own result"))],
    ["swipes", () => fireEvent.touchMove(screen.getByTestId("own result"))],
    [
      "points at another result",
      () => fireEvent.pointerMove(screen.getByTestId("other result")),
    ],
  ])("stays on the results when the person %s meanwhile", async (_, goOn) => {
    const user = await addWizard();
    goOn();

    report("18692", "started");
    expect(screen.queryByText("series page")).toBeNull();

    report("18692", "succeeded");
    expect(screen.queryByText("series page")).toBeNull();
    expect(
      screen.getByRole("link", { name: "Open Wizard" }).getAttribute("href"),
    ).toBe("/library/18692");

    // Also after the last one, until the Search page is opened again.
    await user.click(screen.getByRole("button", { name: "Add Gargoyles" }));
    await screen.findByRole("button", { name: "Adding Gargoyles" });
    report("2045", "started");
    report("2045", "succeeded");
    expect(screen.queryByText("series page")).toBeNull();
    expect(screen.getByRole("link", { name: "Open Gargoyles" })).toBeTruthy();
    act(startSearchVisit);
    expect(mayOpenSeries()).toBe(true);
  });

  it("does not take a pointer resting on the added result for moving on", async () => {
    await addWizard();
    fireEvent.pointerMove(screen.getByTestId("own result"));
    report("18692", "started");
    expect(await screen.findByText("series page")).toBeTruthy();
  });

  it("opens the page when the add ends without an early start", async () => {
    await addWizard();
    report("18692", "succeeded");
    expect(await screen.findByText("series page")).toBeTruthy();
  });

  it.each([
    ["waits", () => {}, true],
    ["goes on", () => fireEvent.wheel(document.body), false],
  ])(
    "after a lost connection, minds whether the person %s",
    async (_, goOn, opens) => {
      await addWizard();
      serveStatus("18692", { status: "adding" });
      await reconnect();
      goOn();
      report("18692", "started");
      expect(!!screen.queryByText("series page")).toBe(opens);
    },
  );

  it.each([
    ["the same one", "Wizard", "18692"],
    ["another one", "Gargoyles", "2045"],
  ])("opens %s when it is added after a restart", async (_, name, comicid) => {
    const user = await addWizard();
    serveStatus("18692", { status: "missing" });
    await reconnect();
    await user.click(screen.getByRole("button", { name: `Add ${name}` }));
    await screen.findByRole("button", { name: `Adding ${name}` });
    report(comicid, "started");
    expect(screen.getByText("series page")).toBeTruthy();
  });

  it("takes a double click for one", async () => {
    const user = await addWizard();
    await user.click(screen.getByRole("button", { name: "Adding Wizard" }));
    report("18692", "started");
    expect(screen.getByText("series page")).toBeTruthy();
  });

  it("opens no page after it told that the add failed", async () => {
    await addWizard();
    server.use(
      http.post(
        "/api/search/add",
        () => new HttpResponse(null, { status: 504 }),
      ),
    );
    fireEvent.click(screen.getByRole("button", { name: "Add Gargoyles" }));
    expect(await screen.findByText("Failed to Add Comic")).toBeTruthy();
    // The server had queued it all the same.
    report("2045", "succeeded");
    expect(screen.queryByText("series page")).toBeNull();
  });

  it.each([
    ["rests where the dialog left it", ["other result", "other result"], true],
    ["goes on to another result", ["other result", "own result"], false],
  ])(
    "after an add from the folder dialog, minds whether the pointer %s",
    async (_, places, opens) => {
      const user = await addWizard();
      report("18692", "failed");
      await user.click(
        screen.getByRole("button", { name: "Add Wizard to a chosen folder" }),
      );
      await user.click(
        await screen.findByRole("button", { name: "Add comic" }),
      );
      await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
      for (const place of places) {
        fireEvent.pointerMove(screen.getByTestId(place));
      }
      report("18692", "started");
      expect(!!screen.queryByText("series page")).toBe(opens);
    },
  );

  it("keeps a retry running that begins before its request is answered", async () => {
    let answer = (_: Response) => {};
    server.use(
      http.post(
        "/api/search/add",
        () => new Promise<Response>((resolve) => (answer = resolve)),
      ),
    );
    render(<SearchAddButton comic={wizard} contentType="comic" />);
    fireEvent.click(screen.getByRole("button", { name: "Add Wizard" }));
    await act(() => new Promise((resolve) => setTimeout(resolve, 50)));
    report("18692", "failed"); // Of the attempt before.
    report("18692", "started");
    answer(HttpResponse.json({ comicid: "18692" }));
    await screen.findByText("Adding comic...");
    expect(screen.getByRole("button", { name: "Adding Wizard" })).toBeTruthy();
  });

  it.each([
    ["once if it was told before", true, 0],
    ["if nobody knows of it", false, 1],
  ])(
    "tells an early failure of a Metron result %s",
    async (_, isTold, toasts) => {
      let answer = (_: Response) => {};
      server.use(
        http.post(
          "/api/search/add",
          () => new Promise<Response>((resolve) => (answer = resolve)),
        ),
      );
      render(<SearchAddButton comic={wizard} contentType="comic" />);
      fireEvent.click(screen.getByRole("button", { name: "Add Wizard" }));
      await act(() => new Promise((resolve) => setTimeout(resolve, 50)));
      const event = addEvent("7", "failed");
      act(() => void settleSeriesAdd(event));
      serveStatus("7", { status: "failed", event });
      if (isTold) act(() => noteToldFailure("7"));
      answer(HttpResponse.json({ comicid: "7" }));
      await screen.findByRole("button", { name: "Add Wizard" });
      await act(() => new Promise((resolve) => setTimeout(resolve, 50)));
      expect(screen.queryAllByText("Failed to Add Comic")).toHaveLength(toasts);
    },
  );

  it("keeps a series that was added again while its deletion was answered", async () => {
    let answer = (_: Response) => {};
    server.use(
      http.post(
        "/api/series/bulk-delete",
        () => new Promise<Response>((resolve) => (answer = resolve)),
      ),
    );
    render(<SearchAddButton comic={wizard} contentType="comic" />);
    const { result } = renderHook(() => useBulkDeleteSeries(), {
      wrapper: createMinimalProviders(),
    });
    let done: Promise<unknown> = Promise.resolve();
    await act(async () => {
      done = result.current.mutateAsync(["18692"]);
      await new Promise((resolve) => setTimeout(resolve, 50));
    });
    act(() => void startSeriesAdd("18692", "Wizard"));
    answer(HttpResponse.json({ results: [{ id: "18692", success: true }] }));
    await act(() => done);
    expect(screen.getByRole("button", { name: "Adding Wizard" })).toBeTruthy();
  });

  it("counts a key pressed on the running button as going on", async () => {
    await addWizard();
    fireEvent.keyDown(screen.getByRole("button", { name: "Adding Wizard" }), {
      key: "Tab",
    });
    report("18692", "started");
    expect(screen.queryByText("series page")).toBeNull();
  });

  it.each([
    ["reported before", () => report("18692", "failed"), 0],
    [
      "of a series deleted meanwhile",
      () => act(() => forgetSeriesAdds(["18692"])),
      1,
    ],
  ])("tells a refusal %s once", async (_, meanwhile, toasts) => {
    let answer = (_: Response) => {};
    server.use(
      http.post(
        "/api/search/add",
        () => new Promise<Response>((resolve) => (answer = resolve)),
      ),
    );
    render(<SearchAddButton comic={wizard} contentType="comic" />);
    fireEvent.click(screen.getByRole("button", { name: "Add Wizard" }));
    await act(() => new Promise((resolve) => setTimeout(resolve, 50)));
    meanwhile();
    answer(new HttpResponse(null, { status: 504 }));
    await act(() => new Promise((resolve) => setTimeout(resolve, 50)));
    expect(screen.queryAllByText("Failed to Add Comic")).toHaveLength(toasts);
    expect(screen.getByRole("button", { name: "Add Wizard" })).toBeTruthy();
  });

  it.each([
    ["is refused", 504],
    ["is accepted", 200],
  ])("keeps a retry when the earlier request %s late", async (_, status) => {
    const answers: ((response: Response) => void)[] = [];
    server.use(
      http.post(
        "/api/search/add",
        () => new Promise<Response>((resolve) => answers.push(resolve)),
      ),
    );
    render(<SearchAddButton comic={wizard} contentType="comic" />);
    fireEvent.click(screen.getByRole("button", { name: "Add Wizard" }));
    await waitFor(() => expect(answers).toHaveLength(1));
    report("18692", "failed");
    fireEvent.click(screen.getByRole("button", { name: "Add Wizard" }));
    await waitFor(() => expect(answers).toHaveLength(2));

    answers[0](HttpResponse.json({ comicid: "other" }, { status }));
    await act(() => new Promise((resolve) => setTimeout(resolve, 50)));
    expect(screen.queryByText("Failed to Add Comic")).toBeNull();
    expect(screen.queryByText("Adding comic...")).toBeNull();
    expect(screen.getByRole("button", { name: "Adding Wizard" })).toBeTruthy();

    answers[1](HttpResponse.json({ comicid: "18692" }));
    await screen.findByText("Adding comic...");
    report("18692", "succeeded");
    expect(screen.getByRole("link", { name: "Open Wizard" })).toBeTruthy();
  });

  it("opens the next one although an earlier add still runs", async () => {
    startSeriesAdd("2045", "Gargoyles"); // On an earlier visit.
    server.use(
      http.post("/api/search/add", () =>
        HttpResponse.json({ success: true, comicid: "18692" }),
      ),
    );
    render(
      <Routes>
        <Route
          path="/"
          element={
            <>
              <SearchAddButton comic={gargoyles} contentType="comic" />
              <SearchAddButton comic={wizard} contentType="comic" />
            </>
          }
        />
        <Route path="/library/:comicId" element={<p>series page</p>} />
      </Routes>,
      { useMemoryRouter: true },
    );
    fireEvent.pointerMove(document.body);
    await userEvent.click(screen.getByRole("button", { name: "Add Wizard" }));
    report("18692", "started");
    expect(screen.getByText("series page")).toBeTruthy();
  });

  it("opens no page for an add that failed, or that was not made here", async () => {
    await addWizard();
    report("18692", "failed");
    expect(screen.getByRole("button", { name: "Add Wizard" })).toBeTruthy();
    act(() => startSeriesAdd("2045", "Gargoyles"));
    report("2045", "started");
    report("2045", "succeeded");
    expect(screen.queryByText("series page")).toBeNull();
  });

  it("offers Add again for an add the server lost, but takes its report", async () => {
    await addWizard();
    serveStatus("18692", { status: "missing" });
    act(moveOn);
    await reconnect();
    expect(screen.getByRole("button", { name: "Add Wizard" })).toBeTruthy();
    report("18692", "started");
    expect(screen.getByRole("button", { name: "Adding Wizard" })).toBeTruthy();
    // But an ended add stays ended.
    report("18692", "succeeded");
    report("18692", "started");
    expect(screen.getByRole("link", { name: "Open Wizard" })).toBeTruthy();
  });

  it("adds a comic straight into a chosen folder", async () => {
    let payload: unknown;
    server.use(
      http.post("/api/search/add", async ({ request }) => {
        payload = await request.json();
        return HttpResponse.json({ success: true, comicid: "18692" });
      }),
    );
    const user = userEvent.setup();
    render(<SearchAddButton comic={wizard} contentType="comic" />);

    await user.click(
      screen.getByRole("button", { name: "Add Wizard to a chosen folder" }),
    );
    await user.type(
      await screen.findByLabelText("Folder"),
      "/magazines/Wizard",
    );
    await user.click(screen.getByRole("button", { name: "Add comic" }));

    await waitFor(() =>
      expect(payload).toEqual({ id: "18692", folder: "/magazines/Wizard" }),
    );
    expect(
      await screen.findByText(
        "Wizard is being added to /magazines/Wizard. Please wait...",
      ),
    ).toBeTruthy();
  });

  it("keeps the folder dialog open with the reason a folder was refused", async () => {
    server.use(
      http.post("/api/search/add", () =>
        HttpResponse.json(
          {
            detail:
              "Folder must be inside a library root, not the root itself.",
          },
          { status: 400 },
        ),
      ),
    );
    const user = userEvent.setup();
    render(<SearchAddButton comic={wizard} contentType="comic" />);

    await user.click(
      screen.getByRole("button", { name: "Add Wizard to a chosen folder" }),
    );
    await user.type(await screen.findByLabelText("Folder"), "/etc");
    await user.click(screen.getByRole("button", { name: "Add comic" }));

    expect((await screen.findByRole("alert")).textContent).toContain(
      "inside a library root",
    );
    // Not in a message besides.
    expect(screen.getAllByText(/inside a library root,/).length).toBe(1);
    expect(
      screen.getByRole("dialog", { name: "Add Wizard to a folder" }),
    ).toBeTruthy();
  });

  it("still adds with one click and no folder", async () => {
    let payload: unknown;
    server.use(
      http.post("/api/search/add", async ({ request }) => {
        payload = await request.json();
        return HttpResponse.json({ success: true, comicid: "18692" });
      }),
    );
    const user = userEvent.setup();
    render(<SearchAddButton comic={wizard} contentType="comic" />);

    await user.click(screen.getByRole("button", { name: "Add Wizard" }));

    await waitFor(() => expect(payload).toEqual({ id: "18692" }));
  });

  const accept = (comicid: string) =>
    server.use(
      http.post("/api/search/add", () =>
        HttpResponse.json({ success: true, comicid }),
      ),
    );
  const openLink = () => screen.queryByRole("link", { name: "Open Wizard" });

  it("stays on the page and links to the series once it is added", async () => {
    accept("18692");
    const path = window.location.pathname;
    const user = userEvent.setup();
    render(<SearchAddButton comic={wizard} contentType="comic" />);

    screen.getByRole("button", { name: "Add Wizard" }).focus();
    await user.keyboard("{Enter}");
    const adding = screen.getByRole("button", { name: "Adding Wizard" });
    expect(document.activeElement).toBe(adding);
    expect(adding.getAttribute("aria-disabled")).toBe("true");
    await screen.findByText("Adding comic...");

    act(moveOn);
    expect(report("18692", "succeeded")).toBeUndefined();
    expect(openLink()?.getAttribute("href")).toBe("/library/18692");
    expect(document.activeElement).toBe(openLink());
    expect(screen.getByText("In library")).toBeTruthy();
    expect(window.location.pathname).toBe(path);
  });

  it("sends one request however often Add is pressed", async () => {
    let requests = 0;
    server.use(
      http.post("/api/search/add", () => {
        requests += 1;
        return HttpResponse.json({ success: true, comicid: "18692" });
      }),
    );
    const user = userEvent.setup();
    render(<SearchAddButton comic={wizard} contentType="comic" />);
    await user.dblClick(screen.getByRole("button", { name: "Add Wizard" }));
    await user.click(screen.getByRole("button", { name: "Adding Wizard" }));
    await screen.findByText("Adding comic...");
    expect(requests).toBe(1);
  });

  it("remembers a running add when its row goes away and comes back", async () => {
    accept("18692");
    const user = userEvent.setup();
    const { unmount } = render(
      <SearchAddButton comic={wizard} contentType="comic" />,
    );
    await user.click(screen.getByRole("button", { name: "Add Wizard" }));
    await screen.findByText("Adding comic...");
    unmount();

    // The server lists a series as in the library from the start of its add.
    const listed = { ...wizard, in_library: true };
    render(<SearchAddButton comic={listed} contentType="comic" />);
    expect(screen.getByRole("button", { name: "Adding Wizard" })).toBeTruthy();

    expect(report("18692", "failed")?.name).toBe("Wizard");
    expect(screen.getByRole("button", { name: "Add Wizard" })).toBeTruthy();
    // Told once.
    expect(report("18692", "failed")).toBeUndefined();
  });

  it.each(["before", "after"])(
    "follows a Metron result under its library ID when the report comes %s the answer",
    async (when) => {
      let answer = () => {};
      server.use(
        http.post("/api/search/add", async () => {
          await new Promise<void>((resolve) => (answer = resolve));
          return HttpResponse.json({ success: true, comicid: "18692" });
        }),
      );
      serveStatus("18692", {
        status: when === "before" ? "added" : "adding",
      });
      const metron = { ...wizard, comicid: "metron-7", id: "metron-7" };
      const user = userEvent.setup();
      render(<SearchAddButton comic={metron} contentType="comic" />);
      await user.click(screen.getByRole("button", { name: "Add Wizard" }));
      await waitFor(() => expect(answer.length).toBe(1));

      if (when === "before") report("18692", "succeeded");
      expect(openLink()).toBeNull();
      answer();
      await screen.findByText("Adding comic...");
      if (when === "after") report("18692", "succeeded");
      await waitFor(() =>
        expect(openLink()?.getAttribute("href")).toBe("/library/18692"),
      );
    },
  );

  it("offers Add again when the server refuses the add", async () => {
    server.use(
      http.post("/api/search/add-manga", () =>
        HttpResponse.json(
          { detail: "Already in the library" },
          { status: 409 },
        ),
      ),
    );
    const user = userEvent.setup();
    render(<SearchAddButton comic={wizard} contentType="manga" />);
    await user.click(screen.getByRole("button", { name: "Add Wizard" }));
    expect(await screen.findByText("Already in the library")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Add Wizard" })).toBeTruthy();
  });

  it.each([
    ["deleted", useDeleteSeries, "18692"],
    ["deleted with others", useBulkDeleteSeries, ["5", "18692"]],
  ] as const)(
    "offers Add again once the series is %s",
    async (_how, useDelete, ids) => {
      accept("18692");
      const user = userEvent.setup();
      render(<SearchAddButton comic={wizard} contentType="comic" />);
      await user.click(screen.getByRole("button", { name: "Add Wizard" }));
      report("18692", "succeeded");
      expect(openLink()).toBeTruthy();

      server.use(
        http.post("/api/series/bulk-delete", () =>
          HttpResponse.json({
            success: true,
            results: [
              { id: "5", success: false },
              { id: "18692", success: true },
            ],
          }),
        ),
      );
      act(() => startSeriesAdd("5", "Other"));
      const { result } = renderHook(() => useDelete(), {
        wrapper: createMinimalProviders(),
      });
      await act(() => result.current.mutateAsync(ids as never));
      expect(openLink()).toBeNull();
      expect(screen.getByRole("button", { name: "Add Wizard" })).toBeTruthy();
      // One the server still adds is not deleted, and still tracked.
      expect(report("5", "failed")?.name).toBe("Other");
    },
  );

  /** Answers "Add" when the test asks for it. */
  const answerLater = (body: object, status = 200) => {
    let answer: (() => void) | undefined;
    server.use(
      http.post("/api/search/add", async () => {
        await new Promise<void>((resolve) => (answer = resolve));
        return HttpResponse.json(body as Record<string, unknown>, { status });
      }),
    );
    return async () => {
      await waitFor(() => expect(answer).toBeTruthy());
      answer!();
    };
  };
  const metron = { ...wizard, comicid: "metron-7", id: "metron-7" };

  it("shows a failure that was reported before the answer", async () => {
    const answer = answerLater({ success: true, comicid: "18692" });
    const user = userEvent.setup();
    render(<SearchAddButton comic={metron} contentType="comic" />);
    await user.click(screen.getByRole("button", { name: "Add Wizard" }));
    const event = addEvent("18692", "failed");
    settleSeriesAdd(event);
    serveStatus("18692", { status: "failed", event });
    await answer();
    expect(await screen.findByText("Couldn't add Wizard")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Add Wizard" })).toBeTruthy();
    expect(screen.queryByText("Adding comic...")).toBeNull();
  });

  it("takes one add from the folder dialog while a Metron result is looked up", async () => {
    let requests = 0;
    let answer = (_: Response) => {};
    server.use(
      http.post("/api/search/add", () => {
        requests += 1;
        return HttpResponse.json({ success: true, comicid: "18692" });
      }),
      http.get(
        "/api/series/18692/add-status",
        () => new Promise<Response>((resolve) => (answer = resolve)),
      ),
    );
    const user = userEvent.setup();
    render(<SearchAddButton comic={metron} contentType="comic" />);
    await user.click(
      screen.getByRole("button", { name: "Add Wizard to a chosen folder" }),
    );
    const submit = await screen.findByRole("button", { name: "Add comic" });
    await user.click(submit);
    await waitFor(() => expect(answer.length).toBe(1));
    await act(() => new Promise((resolve) => setTimeout(resolve, 50)));
    await user.click(submit);
    expect(requests).toBe(1);
    answer(HttpResponse.json({ status: "adding" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  });

  it("doesn't take the report of an earlier add for this one", async () => {
    server.use(
      http.post("/api/search/add", async ({ request }) => {
        const { id } = (await request.json()) as { id: string };
        return HttpResponse.json({
          success: true,
          comicid: id === "5" ? "5" : "18692",
        });
      }),
    );
    serveStatus("18692", { status: "adding" });
    const user = userEvent.setup();
    const other = { ...wizard, comicid: "5", id: "5", name: "Other" };
    render(
      <>
        <SearchAddButton comic={other} contentType="comic" />
        <SearchAddButton comic={metron} contentType="comic" />
      </>,
    );
    await user.click(screen.getByRole("button", { name: "Add Other" }));
    await screen.findByText("Adding comic...");
    report("18692", "failed");
    await user.click(screen.getByRole("button", { name: "Add Wizard" }));
    await waitFor(() =>
      expect(screen.getAllByText("Adding comic...").length).toBe(2),
    );
    expect(screen.getByRole("button", { name: "Adding Wizard" })).toBeTruthy();
  });

  it("isn't mistaken for an add of the same series that failed before", async () => {
    const answer = answerLater({ success: true, comicid: "7" });
    serveStatus("7", { status: "adding" });
    const user = userEvent.setup();
    const { rerender } = render(
      <SearchAddButton key="m" comic={metron} contentType="comic" />,
    );
    await user.click(screen.getByRole("button", { name: "Add Wizard" }));
    report("18692", "failed");
    await answer();
    await screen.findByText("Adding comic...");

    accept("18692");
    rerender(<SearchAddButton key="c" comic={wizard} contentType="comic" />);
    await user.click(screen.getByRole("button", { name: "Add Wizard" }));
    await waitFor(() =>
      expect(screen.getAllByText("Adding comic...").length).toBe(2),
    );
    expect(screen.getByRole("button", { name: "Adding Wizard" })).toBeTruthy();
  });

  it("asks for an add although another one is reported meanwhile", async () => {
    accept("18692");
    serveStatus("18692", () => {
      report("5", "succeeded");
      return { status: "added" };
    });
    const user = userEvent.setup();
    render(<SearchAddButton comic={wizard} contentType="comic" />);
    await user.click(screen.getByRole("button", { name: "Add Wizard" }));
    await screen.findByText("Adding comic...");
    await reconnect();
    expect(openLink()).toBeTruthy();
  });

  it("leaves a retry alone that starts before the answer", async () => {
    accept("18692");
    const user = userEvent.setup();
    render(<SearchAddButton comic={wizard} contentType="comic" />);
    await user.click(screen.getByRole("button", { name: "Add Wizard" }));
    await screen.findByText("Adding comic...");
    serveStatus("18692", () => {
      report("18692", "failed");
      startSeriesAdd("18692", "Wizard");
      return { status: "missing" };
    });
    await reconnect();
    expect(screen.getByRole("button", { name: "Adding Wizard" })).toBeTruthy();
  });

  it.each([
    ["stayed", () => {}],
    ["left the page", startSearchVisit],
  ])(
    "says nothing of adding after a failure was shown, user %s",
    async (_how, leave) => {
      const answer = answerLater({ success: true, comicid: "18692" });
      const user = userEvent.setup();
      render(<SearchAddButton comic={wizard} contentType="comic" />);
      await user.click(screen.getByRole("button", { name: "Add Wizard" }));
      expect(report("18692", "failed")?.name).toBe("Wizard");
      act(leave);
      await answer();
      await new Promise((resolve) => setTimeout(resolve, 50));
      expect(screen.queryByText("Adding comic...")).toBeNull();
      expect(screen.queryByText("Couldn't add Wizard")).toBeNull();
      expect(screen.getByRole("button", { name: "Add Wizard" })).toBeTruthy();
    },
  );

  it("waits for an unanswered request when the connection comes back", async () => {
    const answer = answerLater({ success: true, comicid: "18692" });
    const user = userEvent.setup();
    render(<SearchAddButton comic={wizard} contentType="comic" />);
    await user.click(screen.getByRole("button", { name: "Add Wizard" }));
    serveStatus("18692", { status: "missing" });
    await reconnect();
    await answer();
    await screen.findByText("Adding comic...");
    expect(screen.getByRole("button", { name: "Adding Wizard" })).toBeTruthy();
  });

  it("keeps a report that comes before the answer", async () => {
    accept("18692");
    serveStatus("18692", () => {
      report("18692", "succeeded");
      return { status: "adding" };
    });
    const user = userEvent.setup();
    render(<SearchAddButton comic={wizard} contentType="comic" />);
    await user.click(screen.getByRole("button", { name: "Add Wizard" }));
    await screen.findByText("Adding comic...");
    await reconnect();
    expect(openLink()).toBeTruthy();
  });

  it("leaves the keyboard where the user moved it", async () => {
    accept("18692");
    const user = userEvent.setup();
    render(
      <>
        <SearchAddButton comic={wizard} contentType="comic" />
        <input aria-label="Elsewhere" />
      </>,
    );
    await user.click(screen.getByRole("button", { name: "Add Wizard" }));
    await screen.findByText("Adding comic...");
    await user.click(screen.getByLabelText("Elsewhere"));
    act(() => void report("18692", "succeeded"));
    expect(openLink()).toBeTruthy();
    expect(document.activeElement).toBe(screen.getByLabelText("Elsewhere"));
  });

  it("returns to the row after a folder is accepted", async () => {
    accept("18692");
    const user = userEvent.setup();
    render(<SearchAddButton comic={wizard} contentType="comic" />);
    await user.click(
      screen.getByRole("button", { name: "Add Wizard to a chosen folder" }),
    );
    await user.type(await screen.findByLabelText("Folder"), "/magazines/W");
    await user.click(screen.getByRole("button", { name: "Add comic" }));
    await waitFor(() =>
      expect(document.activeElement?.getAttribute("aria-label")).toBe(
        "Adding Wizard",
      ),
    );
  });

  it.each(["closed the dialog", "left the page"])(
    "shows a refused folder after the user has %s",
    async (how) => {
      const answer = answerLater({ detail: "Not a library folder" }, 400);
      const user = userEvent.setup();
      const { rerender } = render(
        <SearchAddButton comic={wizard} contentType="comic" />,
      );
      await user.click(
        screen.getByRole("button", { name: "Add Wizard to a chosen folder" }),
      );
      await user.type(await screen.findByLabelText("Folder"), "/etc");
      await user.click(screen.getByRole("button", { name: "Add comic" }));
      if (how === "left the page") rerender(<p>Another page</p>);
      else await user.click(screen.getByRole("button", { name: "Cancel" }));
      await answer();
      expect(await screen.findByText("Not a library folder")).toBeTruthy();
    },
  );
});
