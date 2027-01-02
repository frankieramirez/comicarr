import { useMemo } from "react";
import { describe, expect, it } from "vitest";
import userEvent from "@testing-library/user-event";
import { createColumnHelper } from "@tanstack/react-table";
import { render, screen } from "../test-utils";
import { DataTable } from "@/components/data-table/DataTable";
import { DataTableSortHeader } from "@/components/data-table/DataTableSortHeader";
import {
  useTableState,
  type ComicarrTableFeatures,
} from "@/components/data-table/useTableState";

type Row = { id: string; title: string };

const columnHelper = createColumnHelper<ComicarrTableFeatures, Row>();

function TitleTable() {
  const columns = useMemo(
    () =>
      columnHelper.columns([
        columnHelper.accessor("title", {
          header: ({ column }) => (
            <DataTableSortHeader column={column} title="Title" />
          ),
        }),
      ]),
    [],
  );
  const { table } = useTableState({
    data: [
      { id: "1", title: "Alpha" },
      { id: "2", title: "Beta" },
    ],
    columns,
    getRowId: (row) => row.id,
  });
  return <DataTable table={table} />;
}

describe("DataTable sort headers", () => {
  it("exposes sort direction on the column header", async () => {
    const user = userEvent.setup();
    render(<TitleTable />);

    await user.click(screen.getByRole("button", { name: /title/i }));

    expect(
      ["ascending", "descending"].includes(
        screen
          .getByRole("columnheader", { name: /title/i })
          .getAttribute("aria-sort") ?? "",
      ),
    ).toBe(true);
  });
});

/** Makes its columns on every render, as a page does when one thing they use changes. */
function StampTable({ stamp }: { stamp: string }) {
  const columns = columnHelper.columns([
    columnHelper.accessor("title", {
      header: () => <button type="button">Title {stamp}</button>,
      cell: ({ getValue }) => (
        <button type="button">
          {getValue()} {stamp}
        </button>
      ),
    }),
    columnHelper.accessor("id", { header: "Number" }),
  ]);
  const { table } = useTableState({
    data: ROWS,
    columns,
    getRowId: (row) => row.id,
  });
  return <DataTable table={table} longList />;
}

const ROWS: Row[] = [
  { id: "1", title: "Alpha" },
  { id: "2", title: "Beta" },
];

describe("DataTable with new columns", () => {
  it("updates the cells and headings in place", () => {
    const { rerender } = render(<StampTable stamp="1m ago" />);
    const before = [...document.querySelectorAll("button")];
    before[1].focus();

    rerender(<StampTable stamp="2m ago" />);

    const after = [...document.querySelectorAll("button")];
    expect(after.map((button) => button.textContent)).toEqual([
      "Title 2m ago",
      "Alpha 2m ago",
      "Beta 2m ago",
    ]);
    after.forEach((button, n) => expect(button).toBe(before[n]));
    expect(document.activeElement).toBe(before[1]);
  });

  it("still shows plain headings and the value of a column without a cell", () => {
    render(<StampTable stamp="now" />);

    expect(screen.getByRole("columnheader", { name: "Number" })).toBeTruthy();
    expect(screen.getByRole("cell", { name: "2" })).toBeTruthy();
  });
});
