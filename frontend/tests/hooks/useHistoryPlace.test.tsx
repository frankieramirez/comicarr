import { useEffect, useState } from "react";
import { fireEvent, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { Link, Route, Routes, useNavigate, useParams } from "react-router-dom";
import { describe, expect, it } from "vitest";
import { useHistoryScroll, useHistoryState } from "@/hooks/useHistoryPlace";
import { render, screen } from "../test-utils";

function List({ slow = false }: { slow?: boolean }) {
  const { id } = useParams();
  const [page, setPage] = useHistoryState("page", 1);
  const [forgotten, setForgotten] = useHistoryState(null, "fresh");
  const [ready, setReady] = useState(!slow);
  const keepScroll = useHistoryScroll("list", ready);
  return (
    <>
      <h1>
        List {id} page {page} {forgotten}
      </h1>
      <button onClick={() => setPage((current) => current + 1)}>Next</button>
      <button onClick={() => setForgotten("used")}>Use</button>
      <button onClick={() => setReady(true)}>Load</button>
      <div key={page} ref={keepScroll} data-testid="rows" />
      <Link to="/other">Leave</Link>
      <Link to="/list/2">Second list</Link>
    </>
  );
}

function Other() {
  const navigate = useNavigate();
  return (
    <>
      <button onClick={() => navigate(-1)}>Back</button>
      <Link to="/list/1">List again</Link>
    </>
  );
}

function open(slow = false) {
  let back = () => {};
  function Back() {
    const navigate = useNavigate();
    useEffect(() => {
      back = () => navigate(-1);
    }, [navigate]);
    return null;
  }
  render(
    <>
      <Back />
      <Routes>
        <Route path="/list/:id" element={<List slow={slow} />} />
        <Route path="/other" element={<Other />} />
      </Routes>
    </>,
    { route: "/list/1", useMemoryRouter: true },
  );
  return { goBack: () => back() };
}

const rows = () => screen.getByTestId("rows");
const heading = () => screen.getByRole("heading").textContent;
const click = (name: string) =>
  userEvent.click(screen.getByText(name, { selector: "a, button" }));

function scrollTo(top: number) {
  rows().scrollTop = top;
  fireEvent.scroll(rows());
}

describe("useHistoryPlace", () => {
  it("returns to the same page and place on Back, and starts a new visit fresh", async () => {
    open();
    await click("Next");
    await click("Use");
    scrollTo(700);
    await click("Leave");
    await click("Back");

    expect(heading()).toBe("List 1 page 2 fresh");
    expect(rows().scrollTop).toBe(700);

    await click("Leave");
    await click("List again");
    expect(heading()).toBe("List 1 page 1 fresh");
    expect(rows().scrollTop).toBe(0);
  });

  it("starts the next page of a list at its top, also after Back", async () => {
    open();
    scrollTo(700);
    await click("Next");
    expect(rows().scrollTop).toBe(0);
    await click("Leave");
    await click("Back");
    expect(rows().scrollTop).toBe(0);
  });

  it("waits for rows that load late", async () => {
    open(true);
    scrollTo(700);
    await click("Leave");
    await click("Back");
    expect(rows().scrollTop).toBe(0);
    await click("Load");
    expect(rows().scrollTop).toBe(700);
  });

  it("leaves the list alone once the user has scrolled it", async () => {
    open(true);
    scrollTo(700);
    await click("Leave");
    await click("Back");
    scrollTo(40);
    await click("Load");
    expect(rows().scrollTop).toBe(40);
  });

  it("keeps the place of two entries that show the same page", async () => {
    const { goBack } = open();
    await click("Next");
    scrollTo(700);
    await click("Second list");
    await click("Next");
    scrollTo(90);
    goBack();
    await waitFor(() => expect(heading()).toBe("List 1 page 2 fresh"));
    expect(rows().scrollTop).toBe(700);
  });
});
