import type { MangaCoverageKind } from "@/types";

/**
 * The semantic colours a state can take, and the utility class for each use.
 * Data that maps a state to a colour stores the tone, not a class or `var()`.
 */
export type Tone =
  | "active"
  | "wanted"
  | "downloaded"
  | "paused"
  | "ended"
  | "error"
  | "skipped"
  | "in-flight"
  | "muted";

/** Dots and bars. */
export const TONE_FILL: Record<Tone, string> = {
  active: "bg-status-active",
  wanted: "bg-status-wanted",
  downloaded: "bg-status-downloaded",
  paused: "bg-status-paused",
  ended: "bg-status-ended",
  error: "bg-status-error",
  skipped: "bg-status-skipped",
  "in-flight": "bg-in-flight",
  muted: "bg-muted-foreground",
};

/** Icons. Words stay in a foreground colour (DESIGN.md, "Status words"). */
export const TONE_TEXT: Record<Tone, string> = {
  active: "text-status-active",
  wanted: "text-status-wanted",
  downloaded: "text-status-downloaded",
  paused: "text-status-paused",
  ended: "text-status-ended",
  error: "text-status-error",
  skipped: "text-status-skipped",
  "in-flight": "text-in-flight",
  muted: "text-muted-foreground",
};

/** The manga coverage bar and its legend swatches. */
export const COVERAGE_FILL: Record<MangaCoverageKind, string> = {
  chapter: "bg-status-downloaded",
  // Lighter than a chapter file.
  volume: "bg-status-downloaded/50",
  inFlight: "bg-in-flight",
  gap: "bg-status-paused",
  wanted: "bg-status-wanted",
  notWanted: "bg-surface-3",
};
