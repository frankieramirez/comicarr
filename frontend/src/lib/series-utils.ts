import { t } from "@lingui/core/macro";
import type { Comic, StoryArc } from "@/types";

/**
 * The cover widths the server makes, in device pixels (`CoverWidth` in
 * `cover_thumbs.py`). On a 2x screen `ROW` is sharp up to 60px wide, `CARD` up
 * to 120px and `LARGE` up to 180px.
 */
export const COVER_WIDTH = { ROW: 120, CARD: 240, LARGE: 360 } as const;
type CoverWidth = (typeof COVER_WIDTH)[keyof typeof COVER_WIDTH];

/**
 * Same-origin cover URL. Library/detail views must never hotlink provider CDNs.
 * Without a width it is the full cover.
 */
export function seriesCoverSrc(
  comicId: string | null | undefined,
  width?: CoverWidth,
): string | null {
  if (!comicId) return null;
  const src = `/api/metadata/art/${encodeURIComponent(comicId)}`;
  return width ? `${src}?w=${width}` : src;
}

/**
 * Image props for a cover card that grows with the window. The browser takes
 * the full cover only where the card is too wide for the `LARGE` size.
 */
export function coverCardImage(comicId: string | null | undefined) {
  const src = seriesCoverSrc(comicId, COVER_WIDTH.CARD);
  if (!src) return null;
  return {
    src,
    srcSet: [
      `${src} ${COVER_WIDTH.CARD}w`,
      `${seriesCoverSrc(comicId, COVER_WIDTH.LARGE)} ${COVER_WIDTH.LARGE}w`,
      `${seriesCoverSrc(comicId)} 640w`,
    ].join(", "),
    sizes: "auto, 180px",
  };
}

/** Image props for a story arc's picture, in a slot up to 120px wide. */
export function arcImage(arc: Pick<StoryArc, "ArcImage" | "CV_ArcID">) {
  if (!arc.ArcImage) return null;
  const src = (width: CoverWidth) =>
    `/api/storyarcs/images/${arc.CV_ArcID}?w=${width}`;
  return {
    src: src(COVER_WIDTH.ROW),
    srcSet: [
      `${src(COVER_WIDTH.ROW)} 1x`,
      `${src(COVER_WIDTH.CARD)} 2x`,
      `${src(COVER_WIDTH.LARGE)} 3x`,
    ].join(", "),
  };
}

const NON_SYNC_TIMESTAMPS = new Set(["unknown", "error", "none"]);

function isKnownRefreshTimestamp(
  value: string | null | undefined,
): value is string {
  if (value == null) return false;
  const trimmed = value.trim();
  if (!trimmed) return false;
  return !NON_SYNC_TIMESTAMPS.has(trimmed.toLowerCase());
}

/**
 * Series-detail breadcrumb label.
 *
 * `LastUpdated` is the last metadata refresh. `LatestDate` is the latest
 * *release* date (and manga import writes "Unknown" when that is missing),
 * so it must not be shown as a sync time.
 */
export function seriesSyncLabel(
  comic: Pick<Comic, "LastUpdated" | "LatestDate">,
): string {
  if (isKnownRefreshTimestamp(comic.LastUpdated)) {
    const when = comic.LastUpdated.trim();
    return t`last sync ${when}`;
  }
  return t`unsynced`;
}

export function getProgressPercentage(comic: Comic): number {
  const total = parseInt(String(comic.Total)) || 0;
  const have = parseInt(String(comic.Have)) || 0;
  return total > 0 ? Math.round((have / total) * 100) : 0;
}

export function getProgressCategory(comic: Comic): "0" | "partial" | "100" {
  const percentage = getProgressPercentage(comic);
  if (percentage === 0) return "0";
  if (percentage === 100) return "100";
  return "partial";
}
