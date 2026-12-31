import type { TimelineEvent } from "@/components/activity/timeline/types";

let lastEventId = 1000;

/** The server's next report about the add of a series. */
export function addEvent(
  subject_id: string,
  status: "started" | "succeeded" | "failed",
) {
  lastEventId += 1;
  return {
    event_id: lastEventId,
    created_at: "2026-08-01T12:00:00+00:00",
    activity: "add",
    status,
    subject_type: "series",
    subject_id,
    subject_label: "Example",
  } as unknown as TimelineEvent;
}
