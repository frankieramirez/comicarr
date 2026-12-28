import { useState } from "react";
import { describe, expect, it } from "vitest";
import userEvent from "@testing-library/user-event";
import { render, screen } from "../test-utils";
import { DownloadClientsTab } from "@/components/settings/DownloadClientsTab";

function Settings({ onSaved }: { onSaved: (text: string) => void }) {
  const [formData, setFormData] = useState<Record<string, unknown>>({
    enable_torrents: true,
    torrent_downloader: 5,
    qbittorrent_root_routes: "/library/comics | comics",
  });
  return (
    <DownloadClientsTab
      config={{} as never}
      formData={formData as never}
      onChange={(key, value) => {
        if (key === "qbittorrent_root_routes") onSaved(String(value));
        setFormData((current) => ({ ...current, [key]: value }));
      }}
    />
  );
}

describe("category per library folder", () => {
  it("keeps a space while a name with two words is typed", async () => {
    let saved = "";
    const user = userEvent.setup();
    render(<Settings onSaved={(text) => (saved = text)} />);
    await user.click(
      screen.getByRole("button", { expanded: false, name: /qbittorrent/i }),
    );

    const folder = screen.getByRole("textbox", { name: "Library folder 1" });
    await user.type(folder, " and manga ");

    expect((folder as HTMLInputElement).value).toBe(
      "/library/comics and manga ",
    );
    expect(saved).toBe("/library/comics and manga | comics");
  });
});
