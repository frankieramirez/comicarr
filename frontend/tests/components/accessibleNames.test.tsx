import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi, beforeEach } from "vitest";
import { render, renderMinimal, screen } from "../test-utils";
import ImportTable from "@/components/import/ImportTable";
import {
  getImportGroupRowId,
  useImportColumns,
} from "@/components/import/importColumns";
import LibraryScanResults from "@/components/import/LibraryScanResults";
import MatchModal from "@/components/import/MatchModal";
import WantedTable from "@/components/queue/WantedTable";
import { DataTable } from "@/components/data-table/DataTable";
import { useWantedColumns } from "@/components/queue/wantedColumns";
import { useUpcomingColumns } from "@/components/queue/upcomingColumns";
import { useTableState } from "@/components/data-table/useTableState";
import ArcHeader from "@/components/storyarcs/ArcHeader";
import type {
  ImportFile,
  ImportGroup,
  Issue,
  ScanResult,
  StoryArc,
} from "@/types";

vi.mock("@/hooks/useStoryArcs", () => ({
  useDelStoryArc: () => ({ mutate: vi.fn(), isPending: false }),
  useWantAllArcIssues: () => ({ mutate: vi.fn(), isPending: false }),
  useRefreshStoryArc: () => ({ mutate: vi.fn(), isPending: false }),
}));

function assertEveryHasAccessibleName(role: "checkbox" | "button") {
  const all = screen.getAllByRole(role);
  const named = screen.getAllByRole(role, { name: /\S/ });
  expect(named).toHaveLength(all.length);
}

function makeFile(overrides: Partial<ImportFile> = {}): ImportFile {
  return {
    impID: "1",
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
  const files = overrides.files ?? [makeFile()];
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

function issues(count: number): Issue[] {
  return Array.from({ length: count }, (_, index) => {
    const number = index + 1;
    return {
      IssueID: `issue-${number}`,
      ComicID: "series-1",
      ComicName: "Chainsaw Man",
      Issue_Number: String(number),
      IssueName: `Chapter ${number}`,
      IssueDate: "2026-01-01",
      Status: "Wanted",
    } as Issue;
  });
}

function ImportHarness({ imports }: { imports: ImportGroup[] }) {
  const columns = useImportColumns();
  const { table } = useTableState({
    data: imports,
    columns,
    getRowId: getImportGroupRowId,
    selection: { scope: "filtered" },
  });
  return <ImportTable table={table} />;
}

function WantedHarness({ rows }: { rows: Issue[] }) {
  const columns = useWantedColumns();
  const { table } = useTableState({
    data: rows,
    columns,
    getRowId: (row) => row.IssueID,
    selection: { scope: "filtered" },
    initialSorting: [{ id: "DateAdded", desc: true }],
  });
  return <WantedTable table={table} />;
}

function UpcomingHarness({ rows }: { rows: Issue[] }) {
  const columns = useUpcomingColumns();
  const { table } = useTableState({
    data: rows,
    columns,
    getRowId: (row) => row.IssueID,
    selection: { scope: "filtered" },
  });
  return <DataTable table={table} />;
}

const scanResults: ScanResult[] = [
  {
    series_name: "Saga",
    file_count: 2,
    matched: true,
    match: {
      comicid: "4050-1",
      name: "Saga",
      year: "2012",
      confidence: 0.9,
    },
  },
];

const arc: StoryArc = {
  StoryArcID: "arc-1",
  StoryArc: "Infinity Gauntlet",
  TotalIssues: 6,
  Have: 2,
  Total: 6,
  percent: 33,
  SpanYears: "1991",
  CV_ArcID: "123",
  Publisher: "Marvel",
  ArcImage: null,
};

describe("accessible names for unlabeled controls", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  // Group actions moved to the pick panel, so the table has no buttons left.
  it("names ImportTable checkboxes", () => {
    renderMinimal(<ImportHarness imports={[makeGroup()]} />);
    assertEveryHasAccessibleName("checkbox");
  });

  it("names WantedTable checkboxes and buttons", () => {
    render(<WantedHarness rows={issues(1)} />);
    assertEveryHasAccessibleName("checkbox");
    assertEveryHasAccessibleName("button");
  });

  it("names upcoming release checkboxes and buttons", () => {
    render(<UpcomingHarness rows={issues(1)} />);
    assertEveryHasAccessibleName("checkbox");
    assertEveryHasAccessibleName("button");
  });

  it("says that a folder Comic Vine refused was not checked", () => {
    render(
      <LibraryScanResults
        results={[
          {
            series_name: "Refused",
            file_count: 1,
            matched: false,
            error: "server text",
            error_code: "comicvine_refused",
          },
          {
            series_name: "Broken",
            file_count: 1,
            matched: false,
            error: "Could not process this series.",
          },
          { series_name: "Unknown", file_count: 1, matched: false },
        ]}
        scanId="scan-1"
        onConfirm={vi.fn()}
        isConfirming={false}
        type="comic"
      />,
    );
    screen.getByText(/scan again in an hour/);
    expect(screen.queryByText("server text")).toBeNull();
    screen.getByText("Could not process this series.");
    expect(screen.getAllByText("Not checked")).toHaveLength(2);
    expect(screen.getAllByText("No match")).toHaveLength(1);
  });

  it("toggles a scan match once per checkbox, keyboard or row action", async () => {
    const user = userEvent.setup();
    const onConfirm = vi.fn();
    renderMinimal(
      <LibraryScanResults
        results={[
          ...scanResults,
          {
            ...scanResults[0],
            series_name: "Other",
            match: {
              ...scanResults[0].match!,
              comicid: "4050-2",
              name: "Other",
            },
          },
        ]}
        scanId="scan-1"
        onConfirm={onConfirm}
        isConfirming={false}
        type="comic"
      />,
    );
    const checkbox = screen.getByRole("checkbox", { name: "Select Saga" });
    await user.click(checkbox);
    expect(checkbox.getAttribute("aria-checked")).toBe("false");
    checkbox.focus();
    await user.keyboard(" ");
    expect(checkbox.getAttribute("aria-checked")).toBe("true");
    await user.click(screen.getByText("Saga"));
    expect(checkbox.getAttribute("aria-checked")).toBe("false");
    await user.click(
      screen.getByRole("button", { name: "Import Selected (1)" }),
    );
    expect(onConfirm).toHaveBeenCalledWith("scan-1", ["4050-2"], {});
  });

  it("leaves a scan match that is not certain to the person", async () => {
    const user = userEvent.setup();
    const onConfirm = vi.fn();
    renderMinimal(
      <LibraryScanResults
        results={[
          ...scanResults,
          {
            ...scanResults[0],
            series_name: "Thor",
            match: {
              ...scanResults[0].match!,
              comicid: "4050-2",
              name: "Thor",
              unsure: true,
            },
          },
        ]}
        scanId="scan-1"
        onConfirm={onConfirm}
        isConfirming={false}
        type="comic"
      />,
    );
    const [unsure, certain] = screen.getAllByRole("checkbox");
    expect(unsure.getAttribute("aria-label")).toBe("Select Thor");
    expect(unsure.getAttribute("aria-checked")).toBe("false");
    expect(certain.getAttribute("aria-checked")).toBe("true");
    expect(screen.getAllByText(/^Not certain/)).toHaveLength(1);
    await user.click(unsure);
    await user.click(
      screen.getByRole("button", { name: "Import Selected (2)" }),
    );
    expect(onConfirm).toHaveBeenCalledWith("scan-1", ["4050-1", "4050-2"], {});
  });

  it("imports the series that the person chose for a folder", async () => {
    const user = userEvent.setup();
    const onConfirm = vi.fn();
    const choices = [
      { comicid: "1", name: "Thor", year: "1966", issues: "376" },
      { comicid: "2", name: "Thor", year: "2020", issues: "35" },
    ];
    renderMinimal(
      <LibraryScanResults
        results={[
          {
            series_name: "Thor",
            file_count: 2,
            matched: true,
            folder: "/comics/Thor",
            match: { ...choices[0], confidence: 70, unsure: true },
            choices,
          },
          {
            series_name: "Thor (1966)",
            file_count: 2,
            matched: true,
            folder: "/comics/Thor (1966)",
            match: { ...choices[0], confidence: 100 },
          },
        ]}
        scanId="scan-1"
        onConfirm={onConfirm}
        isConfirming={false}
        type="comic"
      />,
    );
    const checkbox = screen.getByRole("checkbox", { name: "Select Thor" });
    const select = screen.getByRole("combobox", { name: "Series for Thor" });
    expect(screen.getByRole("option", { name: "Thor (2020) · 35 issues" }));
    await user.selectOptions(select, "2");
    expect(checkbox.getAttribute("aria-checked")).toBe("true");
    screen.getByText("Thor (2020)");
    await user.click(
      screen.getByRole("button", { name: "Import Selected (2)" }),
    );
    expect(onConfirm).toHaveBeenCalledWith("scan-1", ["1", "2"], {
      "2": "/comics/Thor",
    });
  });

  it("says how many of the selected matches are guesses, and that two folders have one series", async () => {
    const user = userEvent.setup();
    const onConfirm = vi.fn();
    const choices = ["1966", "2014", "2020"].map((year) => ({
      comicid: year,
      name: "Thor",
      year,
      issues: "35",
    }));
    const folder = (name: string, year: string, unsure: boolean) => ({
      series_name: name,
      file_count: 2,
      matched: true,
      folder: `/comics/${name}`,
      match: {
        ...choices.find((c) => c.year === year)!,
        confidence: unsure ? 70 : 100,
        ...(unsure && { unsure }),
      },
      ...(unsure && { choices }),
    });
    renderMinimal(
      <LibraryScanResults
        results={[
          folder("Thor", "2014", true),
          folder("Thor again", "2014", true),
          folder("Old Thor", "1966", true),
          folder("Thor (2020)", "2020", false),
        ]}
        scanId="scan-1"
        onConfirm={onConfirm}
        isConfirming={false}
        type="comic"
      />,
    );
    const pick = (name: string, year: string) =>
      user.selectOptions(
        screen.getByRole("combobox", { name: `Series for ${name}` }),
        year,
      );
    expect(screen.queryByText(/guess/)).toBeNull();
    expect(screen.queryByText(/More than one folder/)).toBeNull();

    await user.click(screen.getByRole("button", { name: "Select All" }));
    screen.getByText("2 of them are guesses. Check their years first.");
    expect(screen.getAllByText(/More than one folder/)).toHaveLength(2);
    screen.getByRole("button", { name: "Import Selected (3)" });

    // What the person chose is no guess, nor is a series that another folder has for certain.
    await pick("Thor again", "2014");
    await pick("Thor again", "1966");
    await pick("Thor", "2020");
    expect(screen.queryByText(/guess/)).toBeNull();
    expect(screen.getAllByText(/More than one folder/)).toHaveLength(4);
    await user.click(
      screen.getByRole("button", { name: "Import Selected (2)" }),
    );
    expect(onConfirm).toHaveBeenCalledWith("scan-1", ["1966", "2020"], {
      "1966": "/comics/Thor again",
      "2020": "/comics/Thor",
    });

    await user.click(screen.getByRole("button", { name: "Deselect All" }));
    expect(screen.queryByText(/More than one folder/)).toBeNull();
  });

  it("names LibraryScanResults checkboxes and buttons", () => {
    renderMinimal(
      <LibraryScanResults
        results={scanResults}
        scanId="scan-1"
        onConfirm={vi.fn()}
        isConfirming={false}
        type="comic"
      />,
    );
    assertEveryHasAccessibleName("checkbox");
    assertEveryHasAccessibleName("button");
  });

  it("names the MatchModal close button", () => {
    renderMinimal(
      <MatchModal
        isOpen
        onClose={vi.fn()}
        importGroup={makeGroup({ ComicName: "Amazing Spider-Man" })}
        onMatch={vi.fn()}
      />,
    );
    assertEveryHasAccessibleName("button");
    expect(screen.getByRole("button", { name: "Close" })).toBeTruthy();
  });

  it("names the ArcHeader delete button", () => {
    render(<ArcHeader arc={arc} />);
    assertEveryHasAccessibleName("button");
    expect(
      screen.getByRole("button", { name: "Delete story arc" }),
    ).toBeTruthy();
  });
});
