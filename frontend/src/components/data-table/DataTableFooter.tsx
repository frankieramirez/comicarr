import { t } from "@lingui/core/macro";
import { Trans } from "@lingui/react/macro";
import type { ReactNode } from "react";
import { ChevronLeft, ChevronRight } from "lucide-react";
import { SEGMENTED_GROUP, SEGMENTED_ITEM } from "@/lib/segmented";

/**
 * The one pagination rail for every table in the app.
 *
 * It reads as the bottom counterpart of the omni status bar: same card
 * surface, same hairline, same lowercase mono voice. Position on the left,
 * movement on the right. Client-paginated tables pass the numbers directly;
 * server-paginated ones go through `DataTableServerPagination`, which is a
 * thin adapter over this.
 */
interface DataTableFooterProps {
  /** 1-based index of the first row on this page. */
  start: number;
  /** 1-based index of the last row on this page. */
  end: number;
  /** Rows in the whole (filtered) set, not just this page. */
  total: number;
  /** 1-based page number. */
  page: number;
  /** Total pages. The pager is hidden when there is only one. */
  pageCount: number;
  onPrevPage: () => void;
  onNextPage: () => void;
  /** Extra state for the left rail, e.g. `3 selected`. */
  notes?: ReactNode;
  /** Rows per page. The size control shows only when all three are given. */
  pageSize?: number;
  pageSizeOptions?: readonly number[];
  onPageSizeChange?: (size: number) => void;
}

const PAGE_BUTTON =
  "inline-flex items-center gap-1 rounded-control border border-border px-2 py-1 transition-colors hover:text-foreground hover:border-muted-foreground/40 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:pointer-events-none disabled:opacity-40";

export function DataTableFooter({
  start,
  end,
  total,
  page,
  pageCount,
  onPrevPage,
  onNextPage,
  notes,
  pageSize,
  pageSizeOptions,
  onPageSizeChange,
}: DataTableFooterProps) {
  return (
    <div className="shrink-0 flex items-center gap-2 border-t border-border-subtle bg-background px-8 py-1.5 mono-meta">
      <span className="tabular-nums" role="status">
        {total === 0 ? t`no rows` : t`${start}–${end} of ${total}`}
      </span>
      {notes != null && (
        <>
          <span aria-hidden="true" className="text-muted-foreground/40">
            ·
          </span>
          <span>{notes}</span>
        </>
      )}
      <div className="ms-auto flex flex-wrap items-center justify-end gap-x-3 gap-y-1">
        {pageSize != null && pageSizeOptions && onPageSizeChange && (
          <div
            role="group"
            aria-label={t`Rows per page`}
            className={SEGMENTED_GROUP}
          >
            {pageSizeOptions.map((size) => (
              <button
                key={size}
                type="button"
                aria-pressed={size === pageSize}
                className={SEGMENTED_ITEM}
                onClick={() => {
                  if (size !== pageSize) onPageSizeChange(size);
                }}
              >
                {size}
              </button>
            ))}
          </div>
        )}
        {pageCount > 1 && (
          <nav aria-label={t`Pagination`} className="flex items-center gap-2">
            <button
              type="button"
              aria-label={t`Previous page`}
              className={PAGE_BUTTON}
              onClick={onPrevPage}
              disabled={page <= 1}
            >
              <ChevronLeft className="w-3 h-3" aria-hidden="true" />
              <Trans>prev</Trans>
            </button>
            <span className="px-1 tabular-nums">
              <Trans>
                page {page} of {pageCount}
              </Trans>
            </span>
            <button
              type="button"
              aria-label={t`Next page`}
              className={PAGE_BUTTON}
              onClick={onNextPage}
              disabled={page >= pageCount}
            >
              <Trans>next</Trans>
              <ChevronRight className="w-3 h-3" aria-hidden="true" />
            </button>
          </nav>
        )}
      </div>
    </div>
  );
}
