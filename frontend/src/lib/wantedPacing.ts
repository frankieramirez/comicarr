import { plural, t } from "@lingui/core/macro";
/** Wording for the Wanted pacing banner and per-series ETAs. */

/** "~18 min", "~5 hours", "~14 days" for a duration in hours. */
export function approxDuration(hours: number): string {
  if (hours < 1) {
    const minutes = Math.max(1, Math.round(hours * 60));
    return t`~${minutes} min`;
  }
  if (hours < 36) {
    const whole = Math.round(hours);
    return plural(whole, { one: "~# hour", other: "~# hours" });
  }
  const days = Math.round(hours / 24);
  return plural(days, { one: "~# day", other: "~# days" });
}

/** "every 6 hours" for a search interval in minutes. */
export function everyLabel(minutes: number): string {
  if (minutes % 1440 === 0) {
    const days = minutes / 1440;
    return plural(days, { one: "every day", other: "every # days" });
  }
  if (minutes % 60 === 0) {
    const hours = minutes / 60;
    return plural(hours, { one: "every hour", other: "every # hours" });
  }
  return plural(minutes, { one: "every minute", other: "every # minutes" });
}

export function untilLabel(
  iso: string | null | undefined,
  now: number = Date.now(),
): string | null {
  if (!iso) return null;
  const at = new Date(iso).getTime();
  if (Number.isNaN(at)) return null;
  const minutes = Math.round((at - now) / 60_000);
  if (minutes <= 0) return t`any moment now`;
  if (minutes < 60) return t`in ${minutes} min`;
  const hours = Math.round(minutes / 60);
  return plural(hours, { one: "in # hour", other: "in # hours" });
}
