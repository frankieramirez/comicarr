import { describe, expect, it } from "vitest";
import {
  COVER_WIDTH,
  coverCardImage,
  seriesCoverSrc,
} from "@/lib/series-utils";

describe("seriesCoverSrc", () => {
  it("returns the cache-first art proxy for library ids", () => {
    expect(seriesCoverSrc("md-onepiece")).toBe("/api/metadata/art/md-onepiece");
    expect(seriesCoverSrc("mal-13")).toBe("/api/metadata/art/mal-13");
  });

  it("encodes the id and never emits a provider CDN", () => {
    const src = seriesCoverSrc("md-abc/../x");
    expect(src).toBe("/api/metadata/art/md-abc%2F..%2Fx");
  });

  it("returns null when there is no series id", () => {
    expect(seriesCoverSrc(null)).toBeNull();
    expect(seriesCoverSrc(undefined)).toBeNull();
    expect(seriesCoverSrc("")).toBeNull();
  });

  it("asks for a small copy when given a width", () => {
    expect(seriesCoverSrc("mal-13", COVER_WIDTH.ROW)).toBe(
      "/api/metadata/art/mal-13?w=120",
    );
  });
});

describe("coverCardImage", () => {
  it("offers the full cover for cards wider than the card size", () => {
    expect(coverCardImage("mal-13")).toEqual({
      src: "/api/metadata/art/mal-13?w=240",
      srcSet:
        "/api/metadata/art/mal-13?w=240 240w, /api/metadata/art/mal-13?w=360 360w, /api/metadata/art/mal-13 640w",
      sizes: "auto, 180px",
    });
    expect(coverCardImage(null)).toBeNull();
  });
});
