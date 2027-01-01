import { describe, expect, it } from "vitest";
import { delay, http, HttpResponse } from "msw";
import { Route, Routes, useLocation } from "react-router-dom";
import { act } from "react";
import userEvent from "@testing-library/user-event";
import CommandPalette from "@/components/layout/CommandPalette";
import { openCommandPalette } from "@/lib/commandPalette";
import { server } from "../mocks/server";
import { createTestQueryClient, render, screen } from "../test-utils";

function Where() {
  const location = useLocation();
  return <div data-testid="where">{location.pathname + location.search}</div>;
}

function renderPalette(queryClient = createTestQueryClient()) {
  return render(
    <>
      <CommandPalette />
      <Routes>
        <Route path="*" element={<Where />} />
      </Routes>
    </>,
    { useMemoryRouter: true, queryClient },
  );
}

describe("CommandPalette", () => {
  it("finds a series from the library and opens it with Enter", async () => {
    server.use(
      http.get("/api/series/names", () =>
        HttpResponse.json([
          {
            ComicID: "1",
            ComicName: "Magi",
            Status: "Active",
            Have: 248,
            Total: 369,
          },
          { ComicID: "2", ComicName: "Dandadan", Status: "Active" },
        ]),
      ),
    );
    const user = userEvent.setup();
    renderPalette();

    act(() => openCommandPalette());
    const input = await screen.findByRole("combobox", {
      name: "Command palette search",
    });
    await user.type(input, "mag");

    const option = await screen.findByRole("option", { name: /Magi/ });
    expect(option.getAttribute("aria-selected")).toBe("true");
    expect(screen.queryByRole("option", { name: /Dandadan/ })).toBeNull();

    await user.keyboard("{Enter}");
    expect(screen.getByTestId("where").textContent).toBe("/library/1");
  });

  it("finds a name typed without its marks, the ones that start with it first", async () => {
    const names = ["Amazing", "Marvel", "Superior", "Ultimate", "Web of"];
    server.use(
      http.get("/api/series/names", () =>
        HttpResponse.json(
          [...names.map((name) => `${name} Spider-Man`), "Spider-Man"].map(
            (ComicName, id) => ({ ComicID: String(id), ComicName }),
          ),
        ),
      ),
    );
    const user = userEvent.setup();
    renderPalette();

    act(() => openCommandPalette());
    await user.type(
      await screen.findByRole("combobox", { name: "Command palette search" }),
      "spiderman",
    );

    await screen.findByRole("option", { name: /Amazing Spider-Man/ });
    expect(screen.getAllByRole("option")[0].textContent).toBe("Spider-Man");
  });

  it.each([
    [
      "What If?",
      ["Aunt", "Civil War?", "Dark?", "Ghost", "Hulk", "Iron"]
        .map((rest) => `What If ${rest}`)
        .concat("What If?"),
    ],
    ["Hawk and Dove", ["Hawk & Dove", "Hawk and Dove"]],
    ["Batman:", ["Batman", "Batman & Robin", "The Batman: Year One"]],
  ])("puts the names that have %j as typed first", async (typed, names) => {
    server.use(
      http.get("/api/series/names", () =>
        HttpResponse.json(
          names.map((ComicName, id) => ({ ComicID: String(id), ComicName })),
        ),
      ),
    );
    const user = userEvent.setup();
    renderPalette();

    act(() => openCommandPalette());
    await user.type(
      await screen.findByRole("combobox", { name: "Command palette search" }),
      typed,
    );
    await screen.findByRole("option", { name: names[0] });
    await user.keyboard("{Enter}");

    expect(screen.getByTestId("where").textContent).toBe(
      `/library/${names.length - 1}`,
    );
  });

  it("offers to add a series and jumps to pages by name", async () => {
    const user = userEvent.setup();
    renderPalette();

    act(() => openCommandPalette());
    const input = await screen.findByRole("combobox", {
      name: "Command palette search",
    });
    await user.type(input, "wan");

    expect(
      screen.getByRole("option", { name: /Add a series matching “wan”/ }),
    ).toBeTruthy();
    await user.click(screen.getByRole("option", { name: /^Wanted/ }));
    expect(screen.getByTestId("where").textContent).toBe("/wanted");
  });

  it("downloads the series names only once opened, and only the first time", async () => {
    let requests = 0;
    server.use(
      http.get("/api/series/names", () => {
        requests += 1;
        return HttpResponse.json([
          { ComicID: "1", ComicName: "Magi", Status: "Active" },
        ]);
      }),
    );
    const user = userEvent.setup();
    renderPalette();
    await act(() => new Promise((resolve) => setTimeout(resolve, 20)));
    expect(requests).toBe(0);

    for (let i = 0; i < 2; i += 1) {
      act(() => openCommandPalette());
      await user.type(await screen.findByRole("combobox"), "mag");
      await screen.findByRole("option", { name: /Magi/ });
      await user.keyboard("{Escape}");
    }
    expect(requests).toBe(1);
  });

  it("shows a library already in the cache until the names arrive", async () => {
    let release = () => {};
    const held = new Promise<void>((resolve) => (release = resolve));
    server.use(
      http.get("/api/series/names", async () => {
        await held;
        return HttpResponse.json([{ ComicID: "2", ComicName: "Magus" }]);
      }),
    );
    const user = userEvent.setup();
    const queryClient = createTestQueryClient();
    queryClient.setQueryDefaults(["series"], { gcTime: Infinity });
    queryClient.setQueryData(["series"], [{ ComicID: "1", ComicName: "Magi" }]);
    renderPalette(queryClient);

    act(() => openCommandPalette());
    await user.type(await screen.findByRole("combobox"), "mag");
    expect(screen.getByRole("option", { name: /Magi/ })).toBeTruthy();
    expect(screen.queryByRole("status")).toBeNull();
    release();
    await screen.findByRole("option", { name: /Magus/ });
  });

  it("holds Enter while the library loads instead of adding a series", async () => {
    let release = () => {};
    const held = new Promise<void>((resolve) => (release = resolve));
    server.use(
      http.get("/api/series/names", async () => {
        await held;
        await delay(1);
        return HttpResponse.json([
          { ComicID: "1", ComicName: "Magi", Status: "Active" },
        ]);
      }),
    );
    const user = userEvent.setup();
    renderPalette();
    act(() => openCommandPalette());
    await user.type(await screen.findByRole("combobox"), "mag");
    expect(screen.getByRole("status").textContent).toBe(
      "Loading your library…",
    );
    await user.keyboard("{Enter}");
    expect(screen.getByTestId("where").textContent).toBe("/");

    // A row picked while loading stays picked when series arrive above it.
    await user.keyboard("{ArrowDown}");
    release();
    await screen.findByRole("option", { name: /Magi/ });
    expect(screen.queryByRole("status")).toBeNull();
    expect(
      screen
        .getByRole("option", { name: /Add a series/ })
        .getAttribute("aria-selected"),
    ).toBe("true");
  });
});
