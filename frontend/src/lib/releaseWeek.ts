import { plural, t } from "@lingui/core/macro";
import { formatDate } from "@/lib/intl";
/**
 * Week helpers shared by Releases > Mine and Industry. Weeks are
 * Sunday-based, matching the weekly pull list the backend stores.
 */

export function isoDay(date: Date): string {
  const y = date.getFullYear();
  const m = String(date.getMonth() + 1).padStart(2, "0");
  const d = String(date.getDate()).padStart(2, "0");
  return `${y}-${m}-${d}`;
}

/**
 * The reader's own date, for the reads that pick a week. The server can be in
 * another time zone, where it is already, or still, another week.
 */
export function todayParam(): string {
  return `today=${isoDay(new Date())}`;
}

/** Local midnight for an ISO day, so day arithmetic never crosses a zone. */
export function parseDay(iso: string): Date {
  const [y, m, d] = iso.slice(0, 10).split("-").map(Number);
  return new Date(y, (m || 1) - 1, d || 1);
}

/** The Sunday that opens the week holding `today`. */
export function weekStart(today: Date): string {
  const sunday = new Date(today);
  sunday.setHours(0, 0, 0, 0);
  sunday.setDate(today.getDate() - today.getDay());
  return isoDay(sunday);
}

/** Seven ISO days starting at `start`. */
export function weekDays(start: string): string[] {
  const first = parseDay(start);
  return Array.from({ length: 7 }, (_, i) => {
    const day = new Date(first);
    day.setDate(first.getDate() + i);
    return isoDay(day);
  });
}

export function formatDay(iso: string, withYear: boolean): string {
  return formatDate(parseDay(iso), {
    month: "short",
    day: "numeric",
    year: withYear ? "numeric" : undefined,
  });
}

/** "Wednesday, Nov 11", for a day group heading. */
export function dayHeading(iso: string): string {
  return formatDate(parseDay(iso), {
    weekday: "long",
    month: "short",
    day: "numeric",
  });
}

export function weekLabel(offset: number): string {
  if (offset === 0) return t`This week`;
  if (offset === 1) return t`Next week`;
  if (offset === -1) return t`Last week`;
  return offset > 1
    ? plural(offset, { one: "In # week", other: "In # weeks" })
    : plural(-offset, { one: "# week ago", other: "# weeks ago" });
}
