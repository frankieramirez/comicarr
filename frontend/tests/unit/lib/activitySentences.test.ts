import { describe, expect, it } from "vitest";
import {
  actorLabel,
  countsOf,
  reasonDetailLine,
  reasonPhrase,
  sentenceFor,
  storyHeadline,
} from "@/components/activity/timeline/sentences";
import type {
  Story,
  TimelineEvent,
} from "@/components/activity/timeline/types";

function event(partial: Partial<TimelineEvent> = {}): TimelineEvent {
  return {
    event_id: 1,
    created_at: "2026-07-10 12:00:00",
    activity: "import",
    status: "succeeded",
    subject_type: "issue",
    subject_id: "iss-1",
    subject_label: "Saga #1",
    ...partial,
  };
}

describe("sentenceFor", () => {
  it("uses couldn't-voice for failures", () => {
    expect(sentenceFor(event({ activity: "download", status: "failed" }))).toBe(
      "Couldn't download Saga #1",
    );
  });

  it("includes provider on grab.succeeded", () => {
    expect(
      sentenceFor(
        event({
          activity: "grab",
          status: "succeeded",
          provider: "GetComics",
        }),
      ),
    ).toBe("Grabbed Saga #1 from GetComics");
  });
});

describe("reasonDetailLine", () => {
  it("says a finished import left its download where it is", () => {
    const line = reasonDetailLine(
      "download_not_removed",
      "/downloads/Saga 001.cbz",
    );
    expect(line).toEqual({
      phrase:
        "it is in your library, but Comicarr may not delete the download, so that stays where it is",
      rawCode: null,
      detail: "/downloads/Saga 001.cbz",
    });
  });
});

describe("reasonPhrase", () => {
  it("maps known codes and degrades unmapped codes without snake_case primary", () => {
    expect(reasonPhrase("disk_full")).toBe(
      "not enough space on the destination volume",
    );
    expect(reasonPhrase("totally_unknown_code_xyz")).toBe(
      "something went wrong",
    );
    expect(reasonPhrase(null)).toBeNull();
  });

  it.each([
    ["untaggable_format", "PDF and 7-Zip files can't hold tags"],
    ["no_pages", "no pages were found in the file"],
    [
      "rar_not_unpacked",
      "Comicarr found no working program to unpack RAR files",
    ],
    ["comicvine_no_details", "Comic Vine gave no details for this issue"],
  ])("says why a file was left untagged: %s", (code, phrase) => {
    expect(reasonPhrase(code)).toBe(phrase);
  });

  it.each([
    ["comicvine_series_gone", "Comic Vine no longer has this series"],
    [
      "comicvine_lists_none",
      "Comic Vine lists no issues for this series any more, so yours stay as they were",
    ],
    [
      "comicvine_lists_few",
      "Comic Vine no longer lists most of your issues, so they stay as they were",
    ],
    [
      "comicvine_other_series",
      "Comic Vine now shows another series in its place, so this one is paused",
    ],
    [
      "comicvine_annual_gone",
      "Comic Vine no longer has an annual of this series, so it stays as it was",
    ],
  ])("says what a refresh found at Comic Vine: %s", (code, phrase) => {
    expect(reasonPhrase(code)).toBe(phrase);
  });

  it.each([
    ["submission_rejected", "the downloader rejected the submission", "extra"],
    [
      "route_not_restart_safe:watchdir",
      "sent to a watch folder, where Comicarr can't follow it",
      "watchdir · extra",
    ],
    [
      "ddl-worker-rejected",
      "the direct download hit an unexpected error",
      "extra",
    ],
  ])("says %s in plain words without the raw code", (code, phrase, detail) => {
    expect(reasonPhrase(code)).toBe(phrase);
    expect(reasonDetailLine(code, "extra")).toEqual({
      phrase,
      rawCode: null,
      detail,
    });
  });

  it("shows a code's cause when there is no other detail", () => {
    expect(
      reasonDetailLine("download_failed_no_auto_handling:unpack").detail,
    ).toBe("unpack");
  });

  it.each(["constructor", "__proto__"])("treats %s as unknown", (code) => {
    expect(reasonPhrase(code)).toBe("something went wrong");
    expect(reasonDetailLine(code).rawCode).toBe(code);
  });

  it("keeps the whole code when its base is unknown", () => {
    expect(reasonDetailLine("weird_token:OSError")).toEqual({
      phrase: "something went wrong",
      rawCode: "weird_token:OSError",
      detail: null,
    });
  });

  it("exposes the raw token only as expand detail for unmapped codes", () => {
    const line = reasonDetailLine("weird_token", "extra");
    expect(line.phrase).toBe("something went wrong");
    expect(line.rawCode).toBe("weird_token");
    expect(line.detail).toBe("extra");

    const mapped = reasonDetailLine("disk_full", null);
    expect(mapped.phrase).toContain("not enough space");
    expect(mapped.rawCode).toBeNull();
  });
});

describe("storyHeadline", () => {
  it("uses the closer sentence when closed and the last event when open", () => {
    const closed: Story = {
      key: "k",
      subject_type: "issue",
      subject_id: "iss-1",
      subject_label: "Saga #1",
      opened_at: "2026-07-10 10:00:00",
      events: [
        event({ activity: "grab", status: "succeeded", event_id: 1 }),
        event({
          activity: "import",
          status: "failed",
          event_id: 2,
          created_at: "2026-07-10 10:10:00",
        }),
      ],
      closer: event({
        activity: "import",
        status: "failed",
        event_id: 2,
        created_at: "2026-07-10 10:10:00",
      }),
    };
    expect(storyHeadline(closed)).toBe("Couldn't import Saga #1");

    const open: Story = {
      ...closed,
      closer: null,
      events: [event({ activity: "grab", status: "succeeded" })],
    };
    expect(storyHeadline(open)).toBe("Grabbed Saga #1");
  });
});

describe("status changes", () => {
  const change = (partial: Partial<TimelineEvent>) =>
    event({ activity: "status_change", status: "succeeded", ...partial });

  it("reads an issue marked wanted or skipped", () => {
    expect(sentenceFor(change({ reason_detail: "Wanted" }))).toBe(
      "Marked Saga #1 wanted",
    );
    expect(
      sentenceFor(change({ subject_type: "annual", reason_detail: "Skipped" })),
    ).toBe("Marked Saga #1 skipped");
  });

  it("reads a series paused or resumed", () => {
    const series = { subject_type: "series", subject_label: "Saga" };
    expect(sentenceFor(change({ ...series, reason_detail: "Paused" }))).toBe(
      "Paused Saga",
    );
    expect(sentenceFor(change({ ...series, reason_detail: "Active" }))).toBe(
      "Resumed Saga",
    );
  });

  it("names the agent that asked, and nobody for Comicarr's own work", () => {
    expect(actorLabel(change({ actor: "mcp" }))).toBe("via MCP");
    expect(actorLabel(change({ actor: null }))).toBeNull();
    expect(actorLabel(event())).toBeNull();
  });
});

describe("run counts", () => {
  it("reads counts a producer stored as JSON in reason_detail", () => {
    const started = event({
      activity: "search",
      status: "started",
      subject_type: "run",
      subject_label: "wanted issues",
      reason_detail: '{"accepted":3}',
      actor: "mcp",
    });
    expect(countsOf(started)?.accepted).toBe(3);
    expect(sentenceFor(started)).toBe("Searching 3 wanted issues");
  });

  it("ignores a detail that is not counts", () => {
    expect(countsOf(event({ reason_detail: "Wanted" }))).toBeNull();
    expect(
      countsOf(event({ subject_type: "run", reason_detail: "not json" })),
    ).toBeNull();
  });
});
