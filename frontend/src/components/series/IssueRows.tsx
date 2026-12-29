import { startTransition, useDeferredValue, useEffect, useState } from "react";
import IssueRow, { type IssueRowContext } from "@/components/series/IssueRow";
import { issueRowKey } from "@/lib/issueLedger";
import type { Issue, SettableIssueStatus } from "@/types";

/** More rows than a tall screen shows, and few enough to add without a pause. */
const CHUNK_ROWS = 100;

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
 * selection is applied the same way: the page answers the click and the ticks
 * follow.
 */
export default function IssueRows({
  issues,
  selectedRows,
  pendingStatuses,
  shelfCount,
  row,
}: IssueRowsProps) {
  const shownSelection = useDeferredValue(selectedRows);
  const [limit, setLimit] = useState(CHUNK_ROWS);
  const count = issues.length;

  // Counting from the current list also makes a filter that shows far more
  // rows than the last one add them in chunks.
  useEffect(() => {
    startTransition(() =>
      setLimit((current) => Math.min(current, count) + CHUNK_ROWS),
    );
  }, [count, limit]);

  return issues.slice(0, limit).map((issue) => {
    const key = issueRowKey(issue);
    return (
      <IssueRow
        key={key}
        {...row}
        issue={issue}
        selected={shownSelection.has(key)}
        pendingStatus={pendingStatuses.get(key)}
        shelfCount={shelfCount ? shelfCount(issue) : null}
      />
    );
  });
}
