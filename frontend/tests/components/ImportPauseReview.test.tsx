import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { http, HttpResponse } from "msw";
import { server } from "../mocks/server";
import { UNCONFIGURED_SEARCH_HEALTH } from "../mocks/searchHealth";
import { renderMinimal, screen, waitFor } from "../test-utils";
import OnboardingDialog from "@/components/onboarding/OnboardingDialog";
import { AcquisitionHealthTab } from "@/components/settings/AcquisitionHealthTab";
import type { SeriesFolders } from "@/hooks/useImportPause";

const READY = "/api/system/acquisition/reconciliation/ready";

const FOUND: SeriesFolders = {
  total: 40,
  checked: 40,
  missing: 0,
  example: null,
};

function health(reason: string | null, extra = {}) {
  return {
    ...UNCONFIGURED_SEARCH_HEALTH,
    maintenance: { blocked: reason !== null, reason, run_id: null, ...extra },
  };
}

const PENDING = "migration_reconciliation_pending_preview";

function pacing(total: number) {
  return {
    series: [],
    counts: {},
    pagination: { total, limit: 1, offset: 0, has_more: false },
    pacing: {
      state: "off",
      total,
      new_issue_days: 14,
      older_search_days: 7,
      search_interval_minutes: 360,
      indexers: 1,
    },
  };
}

beforeEach(() => {
  server.use(
    http.get("/api/wanted/series", () => HttpResponse.json(pacing(1415))),
    http.get("/api/system/migration/series-folders", () =>
      HttpResponse.json(FOUND),
    ),
    http.get("/api/search/health", () => HttpResponse.json(health(PENDING))),
    http.get("/api/system/jobs", () => HttpResponse.json({ jobs: [] })),
    http.get("/api/system/diagnostics", () => HttpResponse.json({})),
  );
});

/** Walks the wizard to its last page; the import has already ended. */
async function wizard(progress: object, onFinish = vi.fn()) {
  server.use(
    http.post("/api/system/migration/preview", () =>
      HttpResponse.json({
        valid: true,
        version: "0.8.3",
        series_count: 40,
        issue_count: 1000,
        tables: [],
        config_categories: [],
        path_warnings: [],
      }),
    ),
    http.post("/api/system/migration/start", () =>
      HttpResponse.json({ status: "started" }),
    ),
    http.get("/api/system/migration/progress", () =>
      HttpResponse.json({ tables_complete: 3, tables_total: 3, ...progress }),
    ),
  );
  renderMinimal(<OnboardingDialog open onFinish={onFinish} />);
  await userEvent.click(screen.getByText("I'm coming from Mylar3"));
  await userEvent.click(screen.getByRole("button", { name: "validate" }));
  await userEvent.click(
    await screen.findByRole("button", { name: /Start migration/ }),
  );
  return onFinish;
}

describe("the pause after a Mylar3 import", () => {
  it("says what a resume starts, then resumes from the wizard once", async () => {
    const asked = vi.fn();
    server.use(
      http.post(READY, async ({ request }) => {
        asked(await request.json());
        return HttpResponse.json({ success: true });
      }),
    );
    const onFinish = await wizard({ status: "complete" });

    expect(
      await screen.findByText(
        "Comicarr will search for up to 1,415 Wanted issues.",
      ),
    ).toBeTruthy();
    expect(
      screen.getByText(/get a search every 6 hours.*each about every 7 days/),
    ).toBeTruthy();
    expect(
      await screen.findByText("All 40 series folders with comics were found."),
    ).toBeTruthy();

    // Both clicks in one tick, before React shows the button as disabled.
    const resume = screen.getByRole("button", { name: "Resume" });
    resume.click();
    resume.click();
    await waitFor(() => expect(onFinish).toHaveBeenCalledTimes(1));
    expect(asked.mock.calls).toEqual([
      [{ reason: "mylar3_import_reviewed_in_wizard" }],
    ]);
  });

  it("warns about series folders that are not here", async () => {
    server.use(
      http.get("/api/system/migration/series-folders", () =>
        HttpResponse.json({
          total: 40,
          checked: 40,
          missing: 12,
          example: "/comics/Saga (2012)",
        }),
      ),
    );
    await wizard({ status: "complete" });
    expect(
      await screen.findByText(
        "12 of 40 series folders are not visible to Comicarr.",
      ),
    ).toBeTruthy();
    expect(screen.getByText("/comics/Saga (2012)")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Resume anyway" })).toBeTruthy();
  });

  it("can still resume, with a warning, when the disk or the server does not answer", async () => {
    server.use(
      http.get("/api/wanted/series", () => HttpResponse.error()),
      http.get("/api/system/migration/series-folders", () =>
        HttpResponse.json({ ...FOUND, checked: 3 }),
      ),
    );
    await wizard({ status: "complete" });
    expect(
      await screen.findByText(/could not check your series folders/),
    ).toBeTruthy();
    await waitFor(() =>
      expect(
        (screen.getByRole("button", { name: "Resume" }) as HTMLButtonElement)
          .disabled,
      ).toBe(false),
    );
  });

  it("leaves the pause alone on Not now", async () => {
    const asked = vi.fn();
    server.use(
      http.post(READY, () => {
        asked();
        return HttpResponse.json({ success: true });
      }),
    );
    const onFinish = await wizard({ status: "complete" });
    await userEvent.click(
      await screen.findByRole("button", { name: "Not now" }),
    );
    expect(onFinish).toHaveBeenCalledTimes(1);
    expect(asked).not.toHaveBeenCalled();
  });

  it("reaches the last page when Comicarr restarted after the import", async () => {
    await wizard({
      status: "idle",
      reconciliation: { state: "pending_preview" },
    });
    expect(await screen.findByText("Your library is ready.")).toBeTruthy();
  });

  it("says after a failed import that work is paused, also when it never began", async () => {
    await wizard({
      status: "blocked",
      error: "Acquisition workers did not drain before migration",
    });
    expect(await screen.findByText("Something went wrong.")).toBeTruthy();
    expect(
      screen.getByText(/Searching and downloading are paused/),
    ).toBeTruthy();
    expect(screen.getByRole("button", { name: "Try again" })).toBeTruthy();
  });

  it("counts a resume whose answer got lost", async () => {
    let paused = true;
    server.use(
      http.get("/api/search/health", () =>
        HttpResponse.json(health(paused ? PENDING : null)),
      ),
      http.post(READY, () => {
        paused = false;
        return HttpResponse.error();
      }),
    );
    const onFinish = await wizard({ status: "complete" });
    await userEvent.click(
      await screen.findByRole("button", { name: "Resume" }),
    );
    await waitFor(() => expect(onFinish).toHaveBeenCalledTimes(1));
  });

  it("explains a refusal while a repair runs and lets the person try again", async () => {
    let refuse = true;
    server.use(
      http.post(READY, () =>
        refuse
          ? HttpResponse.json(
              { success: false, error: "release acquisition maintenance" },
              { status: 423 },
            )
          : HttpResponse.json({ success: true }),
      ),
    );
    const onFinish = await wizard({ status: "complete" });
    const resume = await screen.findByRole("button", { name: "Resume" });
    await userEvent.click(resume);
    expect(
      await screen.findByText(/Another operation still holds automatic work/),
    ).toBeTruthy();
    expect(onFinish).not.toHaveBeenCalled();
    refuse = false;
    await userEvent.click(resume);
    await waitFor(() => expect(onFinish).toHaveBeenCalledTimes(1));
  });
});

describe("Settings > Acquisition health during that pause", () => {
  it.each([PENDING, "migration_reconciliation_failed"])(
    "resumes from %s although no route reads ready",
    async (reason) => {
      let paused = true;
      server.use(
        http.get("/api/search/health", () =>
          HttpResponse.json(health(paused ? reason : null)),
        ),
        http.post(READY, () => {
          paused = false;
          return HttpResponse.json({ success: true });
        }),
      );
      renderMinimal(<AcquisitionHealthTab />);
      await screen.findByText("Paused since the Mylar3 import");
      await screen.findByText("All 40 series folders with comics were found.");
      await userEvent.click(screen.getByRole("button", { name: "Resume" }));
      expect(
        await screen.findByText("Automatic work has resumed."),
      ).toBeTruthy();
      expect(screen.queryByTestId("import-pause-review")).toBeNull();
    },
  );

  it("offers no resume while a repair owns the fence", async () => {
    server.use(
      http.get("/api/search/health", () =>
        HttpResponse.json(
          health("series repair", { run_id: "repair-1", owner: "repair" }),
        ),
      ),
    );
    renderMinimal(<AcquisitionHealthTab />);
    const button = await screen.findByRole("button", {
      name: "Resume automatic acquisition",
    });
    await userEvent.type(screen.getByLabelText("Resume reason"), "done");
    expect((button as HTMLButtonElement).disabled).toBe(true);
    expect(screen.queryByTestId("import-pause-review")).toBeNull();
  });
});
