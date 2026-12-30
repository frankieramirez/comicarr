import { describe, expect, it } from "vitest";
import { render, screen } from "../test-utils";
import ArcHeader from "@/components/storyarcs/ArcHeader";
import StoryArcCard from "@/components/storyarcs/StoryArcCard";
import type { StoryArc } from "@/types";

const arc = {
  StoryArcID: "arc-1",
  CV_ArcID: "55555",
  StoryArc: "Example Event",
  ArcImage: "55555-banner.jpg",
  Total: 4,
  Have: 2,
  percent: 50,
} as StoryArc;

describe("story arc pictures", () => {
  it("asks for a small picture in the list, and only near the screen", () => {
    render(<StoryArcCard arc={arc} />);
    const image = screen.getByRole("img", { name: "Example Event" });

    expect(image.getAttribute("loading")).toBe("lazy");
    expect(image.getAttribute("src")).toBe("/api/storyarcs/images/55555?w=120");
    expect(image.getAttribute("srcset")).toBe(
      "/api/storyarcs/images/55555?w=120 1x, /api/storyarcs/images/55555?w=240 2x, /api/storyarcs/images/55555?w=360 3x",
    );
  });

  it("uses the picture the list already loaded when an arc is opened", () => {
    render(<StoryArcCard arc={arc} />);
    render(<ArcHeader arc={arc} />);
    const [inList, inHeader] = screen.getAllByRole("img", {
      name: "Example Event",
    });

    expect(inHeader.getAttribute("srcset")).toContain("?w=120 1x");
    expect(inHeader.getAttribute("srcset")).toBe(inList.getAttribute("srcset"));
  });

  it("asks for nothing when the arc has no picture", () => {
    render(<StoryArcCard arc={{ ...arc, ArcImage: null }} />);
    expect(screen.queryByRole("img", { name: "Example Event" })).toBeNull();
  });
});
