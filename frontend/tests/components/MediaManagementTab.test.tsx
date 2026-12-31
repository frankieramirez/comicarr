import { describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { fireEvent, render, screen } from "@testing-library/react";
import { MediaManagementTab } from "@/components/settings/MediaManagementTab";

function importFileOperation() {
  return screen.getByRole("combobox", { name: "Import file operation" });
}

describe("MediaManagementTab import file operation", () => {
  it("defaults Import file operation to Same as downloads", () => {
    render(<MediaManagementTab config={{}} formData={{}} onChange={vi.fn()} />);

    expect(importFileOperation().textContent).toContain("Same as downloads");
  });

  it("treats the Mylar-era None string as Same as downloads", () => {
    render(
      <MediaManagementTab
        config={{}}
        formData={{ imp_file_opts: "None" }}
        onChange={vi.fn()}
      />,
    );

    expect(importFileOperation().textContent).toContain("Same as downloads");
  });

  it("shows a stored import mode instead of the inherit label", () => {
    render(
      <MediaManagementTab
        config={{}}
        formData={{ imp_file_opts: "move" }}
        onChange={vi.fn()}
      />,
    );

    expect(importFileOperation().textContent).toContain("Move");
    expect(importFileOperation().textContent).not.toContain(
      "Same as downloads",
    );
  });

  it("matches a padded or mixed-case stored value to the option", () => {
    render(
      <MediaManagementTab
        config={{}}
        formData={{ imp_file_opts: " Copy " }}
        onChange={vi.fn()}
      />,
    );

    expect(importFileOperation().textContent).toContain("Copy");
    expect(importFileOperation().textContent).not.toContain(
      "Same as downloads",
    );
  });

  it("treats whitespace-only values as Same as downloads", () => {
    render(
      <MediaManagementTab
        config={{}}
        formData={{ imp_file_opts: "   " }}
        onChange={vi.fn()}
      />,
    );

    expect(importFileOperation().textContent).toContain("Same as downloads");
  });

  it("saves a chosen mode as its own value", async () => {
    const onChange = vi.fn();
    render(
      <MediaManagementTab config={{}} formData={{}} onChange={onChange} />,
    );

    await userEvent.click(importFileOperation());
    await userEvent.click(await screen.findByRole("option", { name: "Move" }));

    expect(onChange).toHaveBeenCalledWith("imp_file_opts", "move");
  });

  it("saves Same as downloads as an empty value, never the UI sentinel", async () => {
    const onChange = vi.fn();
    render(
      <MediaManagementTab
        config={{}}
        formData={{ imp_file_opts: "move" }}
        onChange={onChange}
      />,
    );

    await userEvent.click(importFileOperation());
    await userEvent.click(
      await screen.findByRole("option", { name: "Same as downloads" }),
    );

    expect(onChange).toHaveBeenCalledWith("imp_file_opts", "");
    expect(onChange).not.toHaveBeenCalledWith("imp_file_opts", "file_opts");
  });

  it("offers IMP_MOVE as a choice beside the import folder", async () => {
    const onChange = vi.fn();
    render(
      <MediaManagementTab
        config={{}}
        formData={{ import_dir: "/imports", imp_move: true }}
        onChange={onChange}
      />,
    );

    const file = screen.getByRole("radio", {
      name: "File them into the library",
    });
    expect((file as HTMLInputElement).checked).toBe(true);
    await userEvent.click(
      screen.getByRole("radio", { name: "Leave them in the import folder" }),
    );
    expect(onChange).toHaveBeenCalledWith("imp_move", false);
  });

  it("saves an auto-import confidence of 0 as 0", () => {
    const onChange = vi.fn();
    render(
      <MediaManagementTab
        config={{}}
        formData={{ auto_import_confidence: 80 }}
        onChange={onChange}
      />,
    );

    fireEvent.change(screen.getByLabelText("Auto-import confidence"), {
      target: { value: "0" },
    });

    expect(onChange).toHaveBeenCalledWith("auto_import_confidence", 0);
  });
});

describe("MediaManagementTab auto-import", () => {
  it("defaults on and lets the operator turn it off without changing confidence", async () => {
    const onChange = vi.fn();
    const { rerender } = render(
      <MediaManagementTab
        config={{}}
        formData={{ auto_import_confidence: 101 }}
        onChange={onChange}
      />,
    );
    const toggle = screen.getByRole("checkbox", { name: /^Auto-import\b/ });
    expect((toggle as HTMLInputElement).checked).toBe(true);
    expect(
      (screen.getByLabelText("Auto-import confidence") as HTMLInputElement)
        .disabled,
    ).toBe(false);
    await userEvent.click(toggle);
    expect(onChange).toHaveBeenCalledExactlyOnceWith(
      "auto_import_enabled",
      false,
    );
    rerender(
      <MediaManagementTab
        config={{}}
        formData={{ auto_import_enabled: false, auto_import_confidence: 101 }}
        onChange={onChange}
      />,
    );
    expect(
      (screen.getByLabelText("Auto-import confidence") as HTMLInputElement)
        .disabled,
    ).toBe(true);
    expect(
      (screen.getByLabelText("Auto-import confidence") as HTMLInputElement)
        .value,
    ).toBe("101");
    await userEvent.click(
      screen.getByRole("checkbox", { name: /^Auto-import\b/ }),
    );
    expect(onChange).toHaveBeenLastCalledWith("auto_import_enabled", true);
    rerender(
      <MediaManagementTab
        config={{}}
        formData={{ auto_import_enabled: true, auto_import_confidence: 101 }}
        onChange={onChange}
      />,
    );
    expect(
      (screen.getByLabelText("Auto-import confidence") as HTMLInputElement)
        .disabled,
    ).toBe(false);
    expect(
      (screen.getByLabelText("Auto-import confidence") as HTMLInputElement)
        .value,
    ).toBe("101");
  });
});

describe("MediaManagementTab offers only what works", () => {
  it("has no switch and no file name variable that nothing reads", () => {
    render(<MediaManagementTab config={{}} formData={{}} onChange={vi.fn()} />);

    expect(screen.getByText(/^Pattern for issue files/).textContent).toBe(
      "Pattern for issue files. Variables: $Series, $Issue, $Year",
    );
    expect(screen.queryByText("Create series folders")).toBeNull();
  });
});
