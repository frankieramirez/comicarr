import type { ReactNode } from "react";
import IssueRow, { type IssueRowContext } from "@/components/series/IssueRow";
import { useRowWindow } from "@/hooks/useRowWindow";
import { issueRowKey } from "@/lib/issueLedger";
import type { Issue } from "@/types";

const BLOCK_ROWS = 10;
/** A one-line row. Only stands in for blocks that have not rendered yet. */
const ROW_HEIGHT_PX = 36;

interface IssueRowsProps {
  issues: Issue[];
  /** Render only the rows in view: see `rendersRowsInView`. */
  windowed: boolean;
  selectedRows: ReadonlySet<string>;
  shelfCount: ((issue: Issue) => number) | null;
  row: IssueRowContext;
}

/** The body rows of the series table. */
export default function IssueRows(props: IssueRowsProps) {
  return props.windowed ? (
    <WindowedRows {...props} />
  ) : (
    props.issues.map((issue) => renderRow(props, issue))
  );
}

function renderRow(
  { selectedRows, shelfCount, row }: IssueRowsProps,
  issue: Issue,
  rowIndex?: number,
): ReactNode {
  const key = issueRowKey(issue);
  return (
    <IssueRow
      key={key}
      {...row}
      issue={issue}
      selected={selectedRows.has(key)}
      shelfCount={shelfCount ? shelfCount(issue) : null}
      rowIndex={rowIndex}
    />
  );
}

function WindowedRows(props: IssueRowsProps) {
  const { issues } = props;
  const blockCount = Math.ceil(issues.length / BLOCK_ROWS);
  const { blocksRef, onFocus, isRendered } = useRowWindow(blockCount);
  return (
    <div ref={blocksRef} onFocus={onFocus}>
      {Array.from({ length: blockCount }, (_, block) => {
        const start = block * BLOCK_ROWS;
        const rows = issues.slice(start, start + BLOCK_ROWS);
        const rendered = isRendered(block);
        // The browser remembers the height a block had (`auto`) and gives it
        // back while the block is empty, so wrapped rows keep their space.
        return (
          <div
            key={block}
            style={{
              containIntrinsicBlockSize: `auto ${rows.length * ROW_HEIGHT_PX}px`,
              contentVisibility: rendered ? undefined : "hidden",
            }}
          >
            {/* The header is row 1. */}
            {rendered &&
              rows.map((issue, index) =>
                renderRow(props, issue, start + index + 2),
              )}
          </div>
        );
      })}
    </div>
  );
}
