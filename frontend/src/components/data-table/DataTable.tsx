import { Trans } from "@lingui/react/macro";
import {
  Fragment,
  memo,
  startTransition,
  useEffect,
  useState,
  type KeyboardEvent,
  type ReactNode,
} from "react";
import type { RowData } from "@tanstack/react-table";
import type {
  ComicarrRow,
  ComicarrTable,
} from "@/components/data-table/useTableState";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { cn } from "@/lib/utils";

interface DataTableProps<TData extends RowData> {
  table: ComicarrTable<TData>;
  onRowClick?: (row: TData) => void;
  renderSubRow?: (row: ComicarrRow<TData>, colSpan: number) => ReactNode;
  /**
   * Rendered above a row, for tables that group rows (Releases by day).
   * Return null for rows that do not open a group.
   */
  renderGroupHeader?: (
    row: ComicarrRow<TData>,
    index: number,
    colSpan: number,
  ) => ReactNode;
  className?: string;
  /** The row a side panel is showing; it stays highlighted. */
  activeRowId?: string;
  /**
   * For lists of hundreds of rows. A row renders again only when its data, its
   * selection or the columns change. A cell that shows anything else (the time,
   * a press being saved) is a component that reads it with a hook. Rows past
   * the first hundred are added in the background.
   */
  longList?: boolean;
}

/** More rows than a tall screen shows, and few enough to add without a pause. */
const CHUNK_ROWS = 100;

export function DataTable<TData extends RowData>({
  table,
  onRowClick,
  renderSubRow,
  renderGroupHeader,
  className,
  activeRowId,
  longList = false,
}: DataTableProps<TData>) {
  const { rows } = table.getRowModel();
  const count = rows.length;
  const [limit, setLimit] = useState(CHUNK_ROWS);
  // Counting from the current rows also makes a filter that shows far more
  // rows than the last one add them in chunks.
  useEffect(() => {
    if (!longList) return;
    startTransition(() =>
      setLimit((current) => Math.min(current, count) + CHUNK_ROWS),
    );
  }, [longList, count, limit]);
  const BodyRow = longList ? LongListRow : DataRow;

  return (
    <div className={cn("min-w-0 px-8", className)}>
      <Table>
        <TableHeader>
          {table.getHeaderGroups().map((headerGroup) => (
            <TableRow
              key={headerGroup.id}
              className="border-b border-border-subtle hover:bg-transparent"
            >
              {headerGroup.headers.map((header) => (
                <TableHead
                  key={header.id}
                  aria-sort={
                    header.column.getCanSort()
                      ? header.column.getIsSorted() === "asc"
                        ? "ascending"
                        : header.column.getIsSorted() === "desc"
                          ? "descending"
                          : "none"
                      : undefined
                  }
                  className="sticky top-0 z-10 h-8 bg-background px-3 py-0 first:ps-2 last:pe-2 text-[11px] font-semibold uppercase tracking-[0.04em] text-muted-foreground"
                  style={
                    header.column.getSize() !== 150
                      ? { width: header.column.getSize() }
                      : undefined
                  }
                >
                  {header.isPlaceholder ? null : (
                    <Content
                      render={header.column.columnDef.header}
                      context={header.getContext()}
                    />
                  )}
                </TableHead>
              ))}
            </TableRow>
          ))}
        </TableHeader>
        <TableBody>
          {count ? (
            (longList ? rows.slice(0, limit) : rows).map((row, index) => {
              const colSpan = table.getAllColumns().length;
              return (
                <Fragment key={row.id}>
                  {renderGroupHeader?.(row, index, colSpan)}
                  <BodyRow
                    row={row as ComicarrRow<RowData>}
                    original={row.original}
                    columns={table.getVisibleLeafColumns()}
                    selected={row.getIsSelected()}
                    active={activeRowId !== undefined && row.id === activeRowId}
                    onRowClick={
                      onRowClick as ((row: RowData) => void) | undefined
                    }
                  />
                  {renderSubRow &&
                    row.getIsExpanded() &&
                    renderSubRow(row, colSpan)}
                </Fragment>
              );
            })
          ) : (
            <TableRow>
              <TableCell
                colSpan={table.getAllColumns().length}
                className="h-24 text-center text-muted-foreground"
              >
                <Trans>No results.</Trans>
              </TableCell>
            </TableRow>
          )}
        </TableBody>
      </Table>
    </div>
  );
}

/**
 * What a column draws in a cell or a heading. Columns are made again whenever
 * something they use changes. With `flexRender` each new `cell` function is a
 * new component to React, which then drops the whole cell and builds another:
 * slow in a long list, and it loses the focus, an open menu and a half-made
 * click. Here the function is only called, so the cell stays and is updated.
 */
function Content<TContext>({
  render,
  context,
}: {
  render?: ReactNode | ((context: TContext) => ReactNode);
  context: TContext;
}) {
  return typeof render === "function" ? render(context) : render;
}

interface DataRowProps {
  row: ComicarrRow<RowData>;
  /** The row's own data; the row object around it is new on every filter. */
  original: RowData;
  columns: unknown;
  selected: boolean;
  active: boolean;
  onRowClick?: (row: RowData) => void;
}

function DataRow({ row, selected, active, onRowClick }: DataRowProps) {
  return (
    <TableRow
      data-state={selected && "selected"}
      aria-current={active ? "true" : undefined}
      className={cn(
        "group/row border-b border-border-subtle hover:bg-surface-1 data-[state=selected]:bg-selection aria-[current=true]:bg-surface-2",
        onRowClick &&
          "cursor-pointer focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/60 focus-visible:ring-offset-2 focus-visible:ring-offset-background",
      )}
      onClick={onRowClick ? () => onRowClick(row.original) : undefined}
      {...(onRowClick && {
        tabIndex: 0,
        onKeyDown: (event: KeyboardEvent) => {
          if (event.target !== event.currentTarget) return;
          if (event.key === "Enter" || event.key === " ") {
            event.preventDefault();
            onRowClick(row.original);
          }
        },
      })}
    >
      {row.getVisibleCells().map((cell) => (
        <TableCell
          key={cell.id}
          className={cn(
            "px-3 py-1.5 first:ps-2 last:pe-2",
            cell.column.columnDef.meta?.cellClassName,
          )}
        >
          <Content
            render={cell.column.columnDef.cell}
            context={cell.getContext()}
          />
        </TableCell>
      ))}
    </TableRow>
  );
}

const LongListRow = memo(
  DataRow,
  (before, after) =>
    before.original === after.original &&
    before.columns === after.columns &&
    before.selected === after.selected &&
    before.active === after.active &&
    before.onRowClick === after.onRowClick,
);
