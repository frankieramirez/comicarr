import { useState } from "react";
import { describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { render, screen, within } from "../test-utils";
import { DdlMirrorOrder } from "@/components/settings/DdlMirrorOrder";

const NOTE =
  "The saved order doesn't list each mirror exactly once. Move a mirror and save to store the order shown.";

function rowNames() {
  const list = screen.getByRole("list", { name: "Mirror order" });
  return within(list)
    .getAllByRole("listitem")
    .map((item) => item.textContent ?? "");
}

function Stateful({
  initial,
  onChange,
}: {
  initial: string;
  onChange: (next: string) => void;
}) {
  const [value, setValue] = useState(initial);
  return (
    <DdlMirrorOrder
      value={value}
      onChange={(next) => {
        setValue(next);
        onChange(next);
      }}
    />
  );
}

describe("GetComics mirror order", () => {
  it("shows the stored order with the ends disabled", () => {
    render(
      <DdlMirrorOrder
        value="mega, mediafire, pixeldrain, main"
        onChange={vi.fn()}
      />,
    );

    expect(rowNames()).toEqual([
      "1Mega",
      "2MediaFire",
      "3Pixeldrain",
      "4GetComics server",
    ]);
    expect(
      screen
        .getByRole("button", { name: "Move Mega up" })
        .hasAttribute("disabled"),
    ).toBe(true);
    expect(
      screen
        .getByRole("button", { name: "Move GetComics server down" })
        .hasAttribute("disabled"),
    ).toBe(true);
    expect(screen.queryByText(NOTE)).toBeNull();
  });

  it("writes the whole order back after each move", async () => {
    const onChange = vi.fn();
    const user = userEvent.setup();
    render(
      <Stateful
        initial="mega, mediafire, pixeldrain, main"
        onChange={onChange}
      />,
    );

    for (let step = 0; step < 3; step += 1) {
      await user.click(
        screen.getByRole("button", { name: "Move GetComics server up" }),
      );
    }

    expect(onChange).toHaveBeenLastCalledWith(
      "main, mega, mediafire, pixeldrain",
    );
    expect(rowNames()[0]).toBe("1GetComics server");
  });

  it("fills in a partial stored order without writing it", () => {
    const onChange = vi.fn();
    render(<DdlMirrorOrder value="main" onChange={onChange} />);

    expect(rowNames()).toEqual([
      "1GetComics server",
      "2Mega",
      "3MediaFire",
      "4Pixeldrain",
    ]);
    expect(screen.getByText(NOTE)).toBeTruthy();
    expect(onChange).not.toHaveBeenCalled();
  });

  it("flags a stored order the downloader would not match", () => {
    render(
      <DdlMirrorOrder
        value="Mega, mediafire, pixeldrain, main"
        onChange={vi.fn()}
      />,
    );

    expect(screen.getByText(NOTE)).toBeTruthy();
  });

  it("shows the default order when nothing is stored", () => {
    render(<DdlMirrorOrder value={undefined} onChange={vi.fn()} />);

    expect(rowNames()[0]).toBe("1Mega");
    expect(screen.queryByText(NOTE)).toBeNull();
  });
});
