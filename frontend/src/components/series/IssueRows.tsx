import {
  startTransition,
  useDeferredValue,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
} from "react";
import IssueRow, { type IssueRowContext } from "@/components/series/IssueRow";
import { useHistoryNote } from "@/hooks/useHistoryPlace";
import { issueRowKey } from "@/lib/issueLedger";
import type { Issue, SettableIssueStatus } from "@/types";

/** More rows than a tall screen shows, and few enough to add without a pause. */
const CHUNK_ROWS = 100;
/** Back starts the list at one of these steps, a little above the old place. */
const STEP_ROWS = CHUNK_ROWS / 2;

interface IssueRowsProps {
  issues: Issue[];
  selectedRows: ReadonlySet<string>;
  pendingStatuses: ReadonlyMap<string, SettableIssueStatus>;
  shelfCount: ((issue: Issue) => number) | null;
  row: IssueRowContext;
}

/**
 * The body rows of the series table. A long series shows its first rows at once
 * and adds the rest in the background, so every row ends up in the page. A new
 * selection, and the lock while a bulk change is saved, are applied the same
 * way: the page answers the click and the rows follow.
 *
 * Back to a place far down shows the rows of that place first. An empty box as
 * tall as the rows above holds their room until they are added.
 */
export default function IssueRows({
  issues,
  selectedRows,
  pendingStatuses,
  shelfCount,
  row,
}: IssueRowsProps) {
  const shownSelection = useDeferredValue(selectedRows);
  const bulkPending = useDeferredValue(row.bulkPending);
  const count = issues.length;
  // How far down each step of rows began, up to the first row on screen.
  const note = useHistoryNote<number[]>("rows");
  const [stepTops] = useState(() => note.read() ?? [0]);
  const [first, setFirst] = useState((stepTops.length - 1) * STEP_ROWS);
  const [limit, setLimit] = useState(first + CHUNK_ROWS);
  const bodyRef = useRef<HTMLDivElement>(null);

  // Counting from the current list also makes a filter that shows far more
  // rows than the last one add them in chunks.
  useEffect(() => {
    startTransition(() => {
      setFirst((current) => Math.max(0, current - CHUNK_ROWS));
      if (first === 0)
        setLimit((current) => Math.min(current, count) + CHUNK_ROWS);
    });
  }, [count, limit, first]);

  // The list may have become shorter since.
  const start = Math.min(
    first,
    Math.floor(Math.max(0, count - 1) / STEP_ROWS) * STEP_ROWS,
  );
  const shownFrom = useRef(start);
  useLayoutEffect(() => {
    shownFrom.current = start;
  }, [start]);

  useLayoutEffect(() => {
    const body = bodyRef.current;
    return () => {
      if (!body) return;
      const bodyTop = body.getBoundingClientRect().top;
      const lines = body.querySelectorAll("[role=row]");
      const tops = [0];
      for (;;) {
        const index = tops.length * STEP_ROWS - shownFrom.current;
        const top =
          index < 0
            ? stepTops[tops.length]
            : lines[index] &&
              lines[index].getBoundingClientRect().top - bodyTop;
        // Stop at the first step that begins on screen, or past the last row.
        if (top === undefined || top + bodyTop > 0) break;
        tops.push(top);
      }
      note.write(tops);
    };
  }, [note, stepTops]);

  const rows = issues.slice(start, limit).map((issue) => {
    const key = issueRowKey(issue);
    return (
      <IssueRow
        key={key}
        {...row}
        bulkPending={bulkPending}
        issue={issue}
        selected={shownSelection.has(key)}
        pendingStatus={pendingStatuses.get(key)}
        shelfCount={shelfCount ? shelfCount(issue) : null}
      />
    );
  });
  return (
    <div role="rowgroup" ref={bodyRef}>
      {start > 0 && (
        <div
          aria-hidden="true"
          style={{ height: stepTops[start / STEP_ROWS] }}
        />
      )}
      {rows}
    </div>
  );
}
