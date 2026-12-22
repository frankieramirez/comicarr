/**
 * Shared CSS-grid column convention for list views that are not yet on
 * `useTableState`.
 *
 * Phone templates keep the title (and one status/action track). Secondary
 * columns use `DESKTOP_COL` so they leave the grid below `md` instead of
 * shrinking the title to a few pixels.
 *
 * `max-md:hidden` leaves the element's own display (block/flex/inline-flex)
 * intact at md+, unlike `hidden md:block` which fights flex utilities.
 */

export const DESKTOP_COL = "max-md:hidden";

/**
 * The sticky header row of those lists. The caller adds its column template,
 * gap and gutter, which its body rows share.
 */
export const GRID_LIST_HEADER =
  "sticky top-0 z-10 grid h-8 items-center border-b border-border-subtle bg-background px-2 text-[11px] font-semibold uppercase tracking-[0.04em] text-muted-foreground";
