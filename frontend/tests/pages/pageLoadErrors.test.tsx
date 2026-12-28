import { describe, expect, it } from "vitest";
import userEvent from "@testing-library/user-event";
import { Route, Routes } from "react-router-dom";
import { http, HttpResponse } from "msw";
import { NuqsAdapter } from "nuqs/adapters/react-router/v7";
import { server } from "../mocks/server";
import { useQueryClient } from "@tanstack/react-query";
import { render, screen, waitFor } from "../test-utils";
import SeriesDetailPage from "@/pages/SeriesDetailPage";
import SeriesListPage from "@/pages/SeriesListPage";
import IssueDetailPage from "@/pages/IssueDetailPage";
import StoryArcDetailPage from "@/pages/StoryArcDetailPage";
import StoryArcsPage from "@/pages/StoryArcsPage";
import SettingsPage from "@/pages/SettingsPage";

const seriesPayload = {
  comic: {
    ComicID: "1",
    ComicName: "Absolute Batman",
    ComicYear: "2024",
    Status: "Active",
  },
  issues: [],
  annuals: [],
};

const issuePayload = {
  IssueID: "issue-23",
  ComicID: "1",
  ComicName: "Absolute Batman",
  Issue_Number: "23",
  IssueName: "Issue 23",
  Status: "Wanted",
};

const arcPayload = {
  StoryArcID: "arc-1",
  StoryArc: "The Death of Superman",
  TotalIssues: 1,
  Have: 0,
  Total: 1,
  percent: 0,
  SpanYears: "1992",
  CV_ArcID: null,
  Publisher: "DC Comics",
  ArcImage: null,
};

function failThenSucceed(
  method: typeof http.get,
  path: string,
  success: object,
  failures = 1,
) {
  let calls = 0;
  server.use(
    method(path, () => {
      calls += 1;
      if (calls <= failures) {
        return HttpResponse.json({ detail: "unavailable" }, { status: 503 });
      }
      return HttpResponse.json(success);
    }),
  );
}

describe("page load ErrorDisplay retry", () => {
  it("retries series detail after a 503", async () => {
    const user = userEvent.setup();
    failThenSucceed(http.get, "/api/series/1", seriesPayload);
    render(
      <Routes>
        <Route path="/library/:comicId" element={<SeriesDetailPage />} />
      </Routes>,
      { route: "/library/1", useMemoryRouter: true },
    );

    expect(
      await screen.findByRole("button", { name: "Try Again" }),
    ).toBeTruthy();
    await user.click(screen.getByRole("button", { name: "Try Again" }));
    expect(
      await screen.findByRole("heading", { level: 1, name: "Absolute Batman" }),
    ).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Try Again" })).toBeNull();
  });

  it("shows series not-found without retry on 404", async () => {
    server.use(
      http.get("/api/series/missing", () =>
        HttpResponse.json({ detail: "not found" }, { status: 404 }),
      ),
    );
    render(
      <Routes>
        <Route path="/library/:comicId" element={<SeriesDetailPage />} />
      </Routes>,
      { route: "/library/missing", useMemoryRouter: true },
    );
    expect(await screen.findByText("Series not found")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Try Again" })).toBeNull();
  });

  it("retries issue detail after a 503", async () => {
    const user = userEvent.setup();
    failThenSucceed(http.get, "/api/metadata/issue/issue-23", issuePayload);
    server.use(
      http.get("/api/series/1", () => HttpResponse.json(seriesPayload)),
    );
    render(
      <Routes>
        <Route
          path="/library/:comicId/issue/:issueId"
          element={<IssueDetailPage />}
        />
      </Routes>,
      { route: "/library/1/issue/issue-23", useMemoryRouter: true },
    );

    expect(
      await screen.findByRole("button", { name: "Try Again" }),
    ).toBeTruthy();
    await user.click(screen.getByRole("button", { name: "Try Again" }));
    expect(await screen.findByTestId("issue-detail-title")).toBeTruthy();
  });

  it("shows issue not-found without retry on 404", async () => {
    server.use(
      http.get("/api/metadata/issue/missing", () =>
        HttpResponse.json({ detail: "No issue found" }, { status: 404 }),
      ),
    );
    render(
      <Routes>
        <Route
          path="/library/:comicId/issue/:issueId"
          element={<IssueDetailPage />}
        />
      </Routes>,
      { route: "/library/1/issue/missing", useMemoryRouter: true },
    );
    expect(await screen.findByText("Issue not found")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Try Again" })).toBeNull();
  });

  it("retries story arc detail after a 503", async () => {
    const user = userEvent.setup();
    failThenSucceed(http.get, "/api/storyarcs/arc-1", {
      arc: arcPayload,
      issues: [],
      missing: [],
    });
    render(
      <Routes>
        <Route
          path="/story-arcs/:storyArcId"
          element={<StoryArcDetailPage />}
        />
      </Routes>,
      { route: "/story-arcs/arc-1", useMemoryRouter: true },
    );

    expect(
      await screen.findByRole("button", { name: "Try Again" }),
    ).toBeTruthy();
    await user.click(screen.getByRole("button", { name: "Try Again" }));
    expect(
      await screen.findByRole("heading", { name: "The Death of Superman" }),
    ).toBeTruthy();
  });

  it("shows story arc not-found without retry on 404", async () => {
    server.use(
      http.get("/api/storyarcs/missing", () =>
        HttpResponse.json({ detail: "not found" }, { status: 404 }),
      ),
    );
    render(
      <Routes>
        <Route
          path="/story-arcs/:storyArcId"
          element={<StoryArcDetailPage />}
        />
      </Routes>,
      { route: "/story-arcs/missing", useMemoryRouter: true },
    );
    expect(await screen.findByText("Story arc not found")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Try Again" })).toBeNull();
  });

  it("retries the story arcs list after a 503", async () => {
    const user = userEvent.setup();
    failThenSucceed(http.get, "/api/storyarcs", [arcPayload]);
    render(<StoryArcsPage />);

    expect(
      await screen.findByRole("button", { name: "Try Again" }),
    ).toBeTruthy();
    await user.click(screen.getByRole("button", { name: "Try Again" }));
    expect(await screen.findByText("The Death of Superman")).toBeTruthy();
  });

  it("retries settings after a 503", async () => {
    const user = userEvent.setup();
    failThenSucceed(
      http.get,
      "/api/config",
      { http_host: "0.0.0.0", http_port: 8090, comic_dir: "/comics" },
      2,
    );
    render(<SettingsPage />);

    expect(
      await screen.findByRole(
        "button",
        { name: "Try Again" },
        { timeout: 5000 },
      ),
    ).toBeTruthy();
    await user.click(screen.getByRole("button", { name: "Try Again" }));
    expect(await screen.findByText("Settings")).toBeTruthy();
    await waitFor(() =>
      expect(screen.queryByRole("button", { name: "Try Again" })).toBeNull(),
    );
  });
});

/** Asks for everything on the screen again, as an issue event does. */
function Refetch() {
  const queryClient = useQueryClient();
  return (
    <button onClick={() => void queryClient.invalidateQueries()}>
      refetch
    </button>
  );
}

describe("a refetch that fails behind a loaded page", () => {
  it.each([
    {
      page: (
        <NuqsAdapter>
          <SeriesListPage />
        </NuqsAdapter>
      ),
      path: "/library",
      route: "/library",
      api: "/api/series",
      title: "Library",
    },
    {
      page: <SeriesDetailPage />,
      path: "/library/:comicId",
      route: "/library/1",
      api: "/api/series/1",
      title: "Absolute Batman",
    },
    {
      page: <IssueDetailPage />,
      path: "/library/:comicId/issue/:issueId",
      route: "/library/1/issue/issue-23",
      api: "/api/metadata/issue/issue-23",
      title: "Absolute Batman #23",
    },
    {
      page: <StoryArcDetailPage />,
      path: "/story-arcs/:storyArcId",
      route: "/story-arcs/arc-1",
      api: "/api/storyarcs/arc-1",
      title: "The Death of Superman",
    },
  ])("leaves $path as it was", async ({ page, path, route, api, title }) => {
    const user = userEvent.setup();
    server.use(
      http.get("/api/series", () => HttpResponse.json([seriesPayload.comic])),
      http.get("/api/series/1", () => HttpResponse.json(seriesPayload)),
      http.get("/api/metadata/issue/issue-23", () =>
        HttpResponse.json(issuePayload),
      ),
      http.get("/api/storyarcs/arc-1", () =>
        HttpResponse.json({ arc: arcPayload, issues: [], missing: [] }),
      ),
    );
    render(
      <>
        <Refetch />
        <Routes>
          <Route path={path} element={page} />
        </Routes>
      </>,
      { route, useMemoryRouter: true },
    );
    await screen.findByRole("heading", { level: 1, name: title });

    let failed = 0;
    server.use(
      http.get(api, () => {
        failed += 1;
        return HttpResponse.json({ detail: "busy" }, { status: 503 });
      }),
    );
    await user.click(screen.getByRole("button", { name: "refetch" }));
    await waitFor(() => expect(failed).toBe(1));
    await new Promise((resolve) => setTimeout(resolve, 50));

    expect(screen.getByRole("heading", { level: 1, name: title })).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Try Again" })).toBeNull();
  });
});
