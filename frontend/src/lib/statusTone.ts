import { t } from "@lingui/core/macro";
import type { IssueDisplayState, SeriesStatus } from "@/types/states.generated";
import type { Tone } from "@/lib/tone";

/**
 * Every issue and series state the backend registry declares
 * (comicarr/app/common/state_machines.py), lowercased. TONES must name each
 * one, so a state added there cannot reach a badge without a translated
 * label and a chosen tone: the build fails first.
 */
type RegisteredStatusKey = Lowercase<IssueDisplayState | SeriesStatus>;

export type StatusBadgeVariant =
  | "default"
  | "active"
  | "paused"
  | "ended"
  | "error"
  | "wanted"
  | "downloaded"
  | "skipped";

export type StatusTone = {
  key: string;
  dot: Tone;
  label: string;
  badgeVariant: StatusBadgeVariant;
};

const MUTED: Omit<StatusTone, "key" | "label"> = {
  dot: "muted",
  badgeVariant: "default",
};

const TONES = {
  active: {
    key: "active",
    get label() {
      return t`Active`;
    },
    dot: "active",
    badgeVariant: "active",
  },
  paused: {
    key: "paused",
    get label() {
      return t`Paused`;
    },
    dot: "paused",
    badgeVariant: "paused",
  },
  ended: {
    key: "ended",
    get label() {
      return t`Ended`;
    },
    dot: "ended",
    badgeVariant: "ended",
  },
  loading: {
    key: "loading",
    get label() {
      return t`Loading`;
    },
    ...MUTED,
  },
  downloaded: {
    key: "downloaded",
    get label() {
      return t`Downloaded`;
    },
    dot: "downloaded",
    badgeVariant: "downloaded",
  },
  wanted: {
    key: "wanted",
    get label() {
      return t`Wanted`;
    },
    dot: "wanted",
    badgeVariant: "wanted",
  },
  skipped: {
    key: "skipped",
    get label() {
      return t`Skipped`;
    },
    dot: "skipped",
    badgeVariant: "skipped",
  },
  ignored: {
    key: "ignored",
    get label() {
      return t`Ignored`;
    },
    dot: "skipped",
    badgeVariant: "skipped",
  },
  reserved: {
    key: "reserved",
    get label() {
      return t`Reserved`;
    },
    dot: "paused",
    badgeVariant: "paused",
  },
  snatched: {
    key: "snatched",
    get label() {
      return t`Snatched`;
    },
    dot: "active",
    badgeVariant: "active",
  },
  archived: {
    key: "archived",
    get label() {
      return t`Archived`;
    },
    ...MUTED,
  },
  // A manga chapter inside an owned volume: not a file of its own, so it
  // stays as quiet as Archived.
  covered: {
    key: "covered",
    get label() {
      return t`Covered`;
    },
    ...MUTED,
  },
  failed: {
    key: "failed",
    get label() {
      return t`Failed`;
    },
    dot: "error",
    badgeVariant: "error",
  },
  // A series its metadata provider returned nothing for.
  error: {
    key: "error",
    get label() {
      return t`Error`;
    },
    dot: "error",
    badgeVariant: "error",
  },
  unknown: {
    key: "unknown",
    get label() {
      return t`Unknown`;
    },
    dot: "paused",
    badgeVariant: "paused",
  },
  // The projection says "Missing" for a wanted issue with no explicit
  // intent; on screen it is Wanted, the word every count uses.
  missing: {
    key: "missing",
    get label() {
      return t`Wanted`;
    },
    dot: "wanted",
    badgeVariant: "wanted",
  },
  queued: {
    key: "queued",
    get label() {
      return t`Queued`;
    },
    dot: "paused",
    badgeVariant: "paused",
  },
  pending: {
    key: "pending",
    get label() {
      return t`Pending`;
    },
    dot: "paused",
    badgeVariant: "paused",
  },
  completed: {
    key: "completed",
    get label() {
      return t`Completed`;
    },
    dot: "active",
    badgeVariant: "active",
  },
  done: {
    key: "done",
    get label() {
      return t`Done`;
    },
    dot: "active",
    badgeVariant: "active",
  },
  "manual review": {
    key: "manual review",
    get label() {
      return t`Manual review`;
    },
    dot: "paused",
    badgeVariant: "paused",
  },
} satisfies Record<RegisteredStatusKey, StatusTone> &
  Record<string, StatusTone>;

/** TONES for lookup by a raw status string, which may be any word at all. */
const TONE_BY_KEY: Record<string, StatusTone> = TONES;

const MANUAL_REVIEW_KEY = "manual review";

export const STATUS_TONE_KEYS = Object.keys(TONES);

function resolveKey(raw: string): string {
  const normalized = raw.trim().toLowerCase();
  if (normalized in TONE_BY_KEY) return normalized;
  if (normalized.includes("fail") || normalized.includes("error")) {
    return "failed";
  }
  if (normalized.includes("manual") || normalized.includes("review")) {
    return MANUAL_REVIEW_KEY;
  }
  if (normalized.includes("snatch")) return "snatched";
  if (normalized.includes("down")) return "active";
  if (normalized.includes("queue")) return "queued";
  if (normalized.includes("pend")) return "pending";
  return "";
}

/** Shared status → `--status-*` token, label, and Badge variant. */
export function statusTone(status?: string | null): StatusTone | null {
  if (!status) return null;
  const key = resolveKey(status);
  if (key && TONE_BY_KEY[key]) {
    const tone = TONE_BY_KEY[key];
    if (status.trim().toLowerCase() === key) return tone;
    return { ...tone, label: status };
  }
  return {
    key: "custom",
    label: status,
    ...MUTED,
  };
}

export function toneStatusForHealth(
  tone: "ready" | "warning" | "danger" | "neutral",
): string {
  switch (tone) {
    case "ready":
      return "active";
    case "warning":
      return "paused";
    case "danger":
      return "failed";
    default:
      return "unknown";
  }
}
