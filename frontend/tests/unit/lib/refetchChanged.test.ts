import { describe, expect, it } from "vitest";
import { QueryClient, QueryObserver } from "@tanstack/react-query";
import { createRefetchChanged } from "@/lib/refetchChanged";

/** A page that is loading the status of an issue, one held answer per read. */
function loadPage() {
  const client = new QueryClient();
  const server = { status: "Wanted" };
  const answers: (() => void)[] = [];
  const observer = new QueryObserver(client, {
    queryKey: ["series", "1"],
    staleTime: Infinity,
    queryFn: () => {
      const read = server.status;
      return new Promise<string>((resolve) =>
        answers.push(() => resolve(read)),
      );
    },
  });
  return {
    client,
    server,
    answers,
    leave: observer.subscribe(() => {}),
    shown: () => observer.getCurrentResult().data,
    changed: createRefetchChanged(client),
  };
}

const settle = () => new Promise((resolve) => setTimeout(resolve, 5));

describe("createRefetchChanged", () => {
  it("asks once more for a first load that changes overtook", async () => {
    const { answers, changed, client, server, shown } = loadPage();
    server.status = "Skipped";
    for (let i = 0; i < 5; i += 1) void changed({ queryKey: ["series"] });
    answers[0]();
    await expect.poll(() => answers.length).toBe(2);
    expect(shown()).toBe("Wanted");
    answers[1]();

    await expect.poll(shown).toBe("Skipped");
    await settle();
    expect(answers).toHaveLength(2);
    expect(client.isFetching()).toBe(0);
  });

  it("reads a page again on the next visit when it was left while loading", async () => {
    const { answers, changed, client, leave, server } = loadPage();
    leave();
    server.status = "Skipped";
    void changed({ queryKey: ["series"] });
    answers[0]();

    const state = () => client.getQueryState(["series", "1"]);
    await expect.poll(() => state()?.isInvalidated).toBe(true);
    expect(state()?.data).toBe("Wanted");
    expect(answers).toHaveLength(1);
  });
});
