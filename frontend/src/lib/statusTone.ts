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

export type StatusTone = {
  key: string;
  dot: Tone;
  label: string;
};

const TONES = {
  active: {
    key: "active",
    get label() {
      return t`Active`;
    },
    dot: "active",
  },
  paused: {
    key: "paused",
    get label() {
      return t`Paused`;
    },
    dot: "paused",
  },
  ended: {
    key: "ended",
    get label() {
      return t`Ended`;
    },
    dot: "ended",
  },
  loading: {
    key: "loading",
    get label() {
      return t`Loading`;
    },
    dot: "muted",
  },
  downloaded: {
    key: "downloaded",
    get label() {
      return t`Downloaded`;
    },
    dot: "downloaded",
  },
  wanted: {
    key: "wanted",
    get label() {
      return t`Wanted`;
    },
    dot: "wanted",
  },
  skipped: {
    key: "skipped",
    get label() {
      return t`Skipped`;
    },
    dot: "skipped",
  },
  ignored: {
    key: "ignored",
    get label() {
      return t`Ignored`;
    },
    dot: "skipped",
  },
  reserved: {
    key: "reserved",
    get label() {
      return t`Reserved`;
    },
    dot: "paused",
  },
  snatched: {
    key: "snatched",
    get label() {
      return t`Snatched`;
    },
    dot: "active",
  },
  archived: {
    key: "archived",
    get label() {
      return t`Archived`;
    },
    dot: "muted",
  },
  // A manga chapter inside an owned volume: not a file of its own, so it
  // stays as quiet as Archived.
  covered: {
    key: "covered",
    get label() {
      return t`Covered`;
    },
    dot: "muted",
  },
  failed: {
    key: "failed",
    get label() {
      return t`Failed`;
    },
    dot: "error",
  },
  // A series its metadata provider returned nothing for.
  error: {
    key: "error",
    get label() {
      return t`Error`;
    },
    dot: "error",
  },
  unknown: {
    key: "unknown",
    get label() {
      return t`Unknown`;
    },
    dot: "paused",
  },
  // The projection says "Missing" for a wanted issue with no explicit
  // intent; on screen it is Wanted, the word every count uses.
  missing: {
    key: "missing",
    get label() {
      return t`Wanted`;
    },
    dot: "wanted",
  },
  queued: {
    key: "queued",
    get label() {
      return t`Queued`;
    },
    dot: "paused",
  },
  pending: {
    key: "pending",
    get label() {
      return t`Pending`;
    },
    dot: "paused",
  },
  completed: {
    key: "completed",
    get label() {
      return t`Completed`;
    },
    dot: "active",
  },
  done: {
    key: "done",
    get label() {
      return t`Done`;
    },
    dot: "active",
  },
  "manual review": {
    key: "manual review",
    get label() {
      return t`Manual review`;
    },
    dot: "paused",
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

/** The dot colour and translated label for a status word. */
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
    dot: "muted",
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
