import { useEffect, useState } from "react";
import { describe, expect, it } from "vitest";
import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { Link, MemoryRouter, Route, Routes } from "react-router-dom";
import { MAIN_ID, useRouteAnnouncer } from "@/hooks/useRouteAnnouncer";

function LatePage() {
  const [title, setTitle] = useState("Series");
  useEffect(() => {
    const timer = setTimeout(() => setTitle("Saga"), 20);
    return () => clearTimeout(timer);
  }, []);
  return <h1>{title}</h1>;
}

/** Ends the loading below. A timer could end it before the test has looked. */
let finishLoading = () => {};

/** Swaps its loading heading for a new element, as RouteLoading does. */
function LoadingPage() {
  const [loaded, setLoaded] = useState(false);
  useEffect(() => {
    finishLoading = () => setLoaded(true);
  }, []);
  return loaded ? (
    <h1>Saga</h1>
  ) : (
    <div data-route-loading>
      <h1>Series</h1>
    </div>
  );
}

function Shell() {
  useRouteAnnouncer();
  return (
    <>
      <Link to="/late">Open series</Link>
      <Link to="/loading">Open slow series</Link>
      <Link to="/form">Open form</Link>
      <main id={MAIN_ID} tabIndex={-1}>
        <Routes>
          <Route path="/" element={<h1>Library</h1>} />
          <Route path="/late" element={<LatePage />} />
          <Route path="/loading" element={<LoadingPage />} />
          <Route
            path="/form"
            element={
              <>
                <h1>Search</h1>
                <input autoFocus aria-label="Query" />
              </>
            }
          />
        </Routes>
      </main>
    </>
  );
}

const start = () =>
  render(
    <MemoryRouter>
      <Shell />
    </MemoryRouter>,
  );

describe("useRouteAnnouncer", () => {
  it("names the first page without moving focus", () => {
    start();
    expect(document.title).toBe("Library · Comicarr");
    expect(document.activeElement).toBe(document.body);
  });

  it("focuses the new page's heading and follows a late rename", async () => {
    start();
    await userEvent.click(screen.getByText("Open series"));
    await waitFor(() =>
      expect(document.activeElement).toBe(screen.getByRole("heading")),
    );
    await waitFor(() => expect(document.title).toBe("Saga · Comicarr"));
  });

  it("waits for a loading page before it moves focus", async () => {
    start();
    await userEvent.click(screen.getByText("Open slow series"));
    await waitFor(() => expect(document.title).toBe("Series · Comicarr"));
    act(() => finishLoading());
    await waitFor(() =>
      expect(document.activeElement).toBe(
        screen.getByRole("heading", { name: "Saga" }),
      ),
    );
  });

  it("leaves focus in a field the page focused itself", async () => {
    start();
    await userEvent.click(screen.getByText("Open form"));
    await waitFor(() => expect(document.title).toBe("Search · Comicarr"));
    expect(document.activeElement).toBe(screen.getByLabelText("Query"));
  });
});
