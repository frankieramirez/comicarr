import { mkdtemp, readdir, realpath, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { afterEach, expect, it, vi } from "vitest";
import {
  ComicarrServer,
  startComicarr,
} from "../e2e/support/comicarr-server.mjs";

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllEnvs();
});

it.each(["seeded", "fresh"])(
  "cleans only the %s server's own directory",
  async (mode) => {
    const parent = await mkdtemp(join(tmpdir(), "comicarr-parent-"));
    try {
      await writeFile(join(parent, "keep"), "unrelated");
      vi.stubEnv("COMICARR_E2E_KEEP_DATA", "0");
      vi.spyOn(ComicarrServer.prototype, "start").mockResolvedValue(undefined);
      const server = await startComicarr({ mode, dataDir: parent });
      expect(dirname(server.dataDir)).toBe(await realpath(parent));
      server.dataDir = parent;
      await server.cleanup();
      expect(await readdir(parent)).toEqual(["keep"]);
    } finally {
      await rm(parent, { recursive: true, force: true });
    }
  },
);

it("rejects blank overrides before preparing a directory", async () => {
  vi.stubEnv("COMICARR_E2E_DATADIR", "");
  // Keep the working directory safe even if validation regresses.
  vi.stubEnv("COMICARR_E2E_KEEP_DATA", "1");
  vi.spyOn(ComicarrServer.prototype, "start").mockResolvedValue(undefined);
  await expect(startComicarr()).rejects.toThrow(/blank/);
  await expect(startComicarr({ mode: "fresh", dataDir: "  " })).rejects.toThrow(
    /blank/,
  );
});

it("reports a missing interpreter and cleans up the failed run", async () => {
  const parent = await mkdtemp(join(tmpdir(), "comicarr-parent-"));
  try {
    vi.stubEnv("COMICARR_E2E_KEEP_DATA", "0");
    vi.stubEnv("COMICARR_E2E_PYTHON", join(parent, "no-python"));
    await expect(startComicarr({ dataDir: parent })).rejects.toMatchObject({
      code: "ENOENT",
    });
    expect(await readdir(parent)).toEqual([]);
  } finally {
    await rm(parent, { recursive: true, force: true });
  }
});
