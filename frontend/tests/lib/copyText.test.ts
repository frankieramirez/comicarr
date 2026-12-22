import { afterEach, describe, expect, it, vi } from "vitest";
import { copyText } from "@/lib/copyText";

function withoutClipboard() {
  vi.stubGlobal("navigator", { ...navigator, clipboard: undefined });
}

afterEach(() => {
  vi.unstubAllGlobals();
  Reflect.deleteProperty(document, "execCommand");
  document.body.replaceChildren();
});

describe("copyText", () => {
  it("copies a selection when the page is served over plain HTTP", async () => {
    withoutClipboard();
    const button = document.createElement("button");
    document.body.append(button);
    button.focus();
    let copied = "";
    document.execCommand = vi.fn(() => {
      copied = (document.activeElement as HTMLTextAreaElement).value;
      return true;
    });

    expect(await copyText("docker compose pull")).toBe(true);

    expect(copied).toBe("docker compose pull");
    expect(document.querySelector("textarea")).toBeNull();
    expect(document.activeElement).toBe(button);
  });

  it("reports failure when the browser offers no way to copy", async () => {
    withoutClipboard();
    expect(await copyText("text")).toBe(false);
  });
});
