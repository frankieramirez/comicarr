import { describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { server } from "../mocks/server";
import { render, screen } from "../test-utils";
import { AiTab } from "@/components/settings/AiTab";

describe("AI connection test", () => {
  it.each([
    [{ success: true, response: "Hello there" }, "Hello there"],
    [{ success: false, error: "Model not found" }, "Model not found"],
  ])("says what the server answered: %j", async (answer, text) => {
    server.use(
      http.post("/api/ai/test", () => HttpResponse.json(answer)),
      http.get("/api/ai/status", () => HttpResponse.json({})),
    );
    const user = userEvent.setup();
    render(
      <AiTab
        config={{} as never}
        formData={
          {
            ai_base_url: "http://localhost:11434/v1",
            ai_model: "example",
          } as never
        }
        onChange={vi.fn()}
      />,
    );

    await user.click(screen.getByRole("button", { name: /test connection/i }));

    expect(await screen.findByText(text)).toBeTruthy();
  });
});
