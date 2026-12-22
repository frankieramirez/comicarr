import { describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { render, screen } from "../test-utils";
import {
  SettingField,
  labelForSelectValue,
} from "@/components/settings/SettingField";

const NZB_CLIENT_OPTIONS = [
  { value: "3", label: "Disabled" },
  { value: "0", label: "SABnzbd" },
  { value: "1", label: "NZBGet" },
  { value: "2", label: "Blackhole" },
];

describe("labelForSelectValue", () => {
  it("maps a coded stored value to its option label", () => {
    expect(labelForSelectValue(NZB_CLIENT_OPTIONS, "3")).toBe("Disabled");
    expect(labelForSelectValue(NZB_CLIENT_OPTIONS, 0)).toBe("SABnzbd");
    expect(labelForSelectValue(NZB_CLIENT_OPTIONS, "missing")).toBeUndefined();
  });
});

describe("SettingField select", () => {
  it("shows the option label on first paint before the popup is opened", () => {
    render(
      <SettingField
        label="NZB client"
        type="select"
        value="3"
        options={NZB_CLIENT_OPTIONS}
        onChange={vi.fn()}
      />,
    );

    const trigger = screen.getByRole("combobox", { name: "NZB client" });
    expect(trigger.textContent).toContain("Disabled");
    expect(trigger.textContent).not.toMatch(/(^|[^A-Za-z])3([^0-9]|$)/);
  });
});

describe("SettingField checkbox", () => {
  it("shows a visible offset ring on a checked toggle when focused", async () => {
    const user = userEvent.setup();
    render(
      <SettingField
        label="Enable notifications"
        type="checkbox"
        checked={true}
        onChange={vi.fn()}
      />,
    );

    await user.tab();
    const input = screen.getByRole("checkbox", {
      name: "Enable notifications",
    });
    expect(document.activeElement).toBe(input);
    const visual = input.nextElementSibling as HTMLElement;
    expect(visual.className).toMatch(/peer-focus-visible:ring-2/);
    expect(visual.className).toMatch(/peer-focus-visible:ring-offset-2/);
    expect(visual.className).toMatch(
      /peer-focus-visible:ring-offset-background/,
    );
  });
});

describe("SettingField ids", () => {
  it("gives two fields with the same label unique ids", () => {
    const { container } = render(
      <>
        <SettingField
          label="Notify on snatch"
          type="checkbox"
          checked={false}
          onChange={vi.fn()}
        />
        <SettingField
          label="Notify on snatch"
          type="checkbox"
          checked={false}
          onChange={vi.fn()}
        />
      </>,
    );

    const boxes = screen.getAllByRole("checkbox", { name: "Notify on snatch" });
    expect(boxes).toHaveLength(2);
    expect(boxes[0].id).not.toBe(boxes[1].id);
    expect(boxes[0].id).toBeTruthy();
    expect(boxes[1].id).toBeTruthy();

    const ids = [...container.querySelectorAll("[id]")]
      .map((el) => el.id)
      .filter(Boolean);
    expect(new Set(ids).size).toBe(ids.length);
  });

  it("points help and error text at the control through aria-describedby", () => {
    render(
      <SettingField
        label="Webhook URL"
        value=""
        onChange={vi.fn()}
        helpText="Discord channel webhook URL"
        error="Enter a URL"
      />,
    );

    const field = screen.getByRole("textbox", { name: "Webhook URL" });
    const describedBy = field.getAttribute("aria-describedby") ?? "";
    expect(describedBy.split(" ")).toEqual(
      expect.arrayContaining([
        screen.getByText("Discord channel webhook URL").id,
        screen.getByText("Enter a URL").id,
      ]),
    );
  });
});

describe("SettingField textarea", () => {
  it("edits a multi-line value such as one path per line", async () => {
    const onChange = vi.fn();
    render(
      <SettingField
        label="Additional library roots"
        type="textarea"
        value={"/comics/Magazines\n/comics/Kids"}
        onChange={onChange}
      />,
    );

    const field = screen.getByRole("textbox", {
      name: "Additional library roots",
    }) as HTMLTextAreaElement;
    expect(field.tagName).toBe("TEXTAREA");
    expect(field.value).toBe("/comics/Magazines\n/comics/Kids");
  });
});

describe("SettingField number", () => {
  it("hands back a number, and NaN rather than a default when cleared", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    render(
      <SettingField
        label="Timeout (seconds)"
        type="number"
        value={3}
        onChange={onChange}
      />,
    );

    const field = screen.getByRole("spinbutton", { name: "Timeout (seconds)" });
    await user.type(field, "0");
    expect(onChange).toHaveBeenLastCalledWith(30);
    await user.clear(field);
    expect(onChange).toHaveBeenLastCalledWith(Number.NaN);
  });

  it("shows NaN as an empty field", () => {
    render(
      <SettingField
        label="Timeout (seconds)"
        type="number"
        value={Number.NaN}
        onChange={vi.fn()}
        error="Enter a whole number."
      />,
    );
    const field = screen.getByRole("spinbutton") as HTMLInputElement;
    expect(field.value).toBe("");
    expect(field.getAttribute("aria-invalid")).toBe("true");
  });
});

describe("SettingField password", () => {
  it("keeps the browser from filling in a saved login", () => {
    render(
      <SettingField
        label="API key"
        type="password"
        value=""
        onChange={vi.fn()}
      />,
    );
    expect(screen.getByLabelText("API key").getAttribute("autocomplete")).toBe(
      "new-password",
    );
  });
});
