import { describe, expect, it } from "vitest";
import { nameRank, nameSearch } from "@/lib/nameSearch";

describe("nameSearch", () => {
  it.each([
    ["spider-man", "Ultimate Spider-Man"],
    ["spider man", "Ultimate Spider-Man"],
    ["spiderman", "Ultimate Spider-Man"],
    ["xmen", "Uncanny X-Men"],
    ["x-men", "Uncanny X Men"],
    ["pokemon", "Pokémon Adventures"],
    ["POKÉMON", "Pokemon Adventures"],
    ["hells par", "Hell's Paradise"],
    ["hell’s", "Hell's Paradise"],
    ["batman and robin", "Batman & Robin"],
    ["batman &", "Batman and Robin"],
    ["shield", "S.H.I.E.L.D."],
    ["rman", "Superman"],
    ["-man", "Spider-Man"],
    ["ワンピ", "ワンピース"],
    [" saga ", "Saga"],
    ["201", 2012],
    ["", null],
  ])("%j finds %j", (typed, name) => {
    expect(nameSearch(typed)(name)).toBe(true);
  });

  it.each([
    ["era", "Wonder All"],
    ["sp", "Hell's Paradise"],
    ["-", "Saga"],
    ["!", "Saga"],
    ["spiderman", "Spider-Woman"],
    ["saga", null],
  ])("%j does not find %j", (typed, name) => {
    expect(nameSearch(typed)(name)).toBe(false);
  });
});

describe("nameRank", () => {
  it.each([
    ["What If?", 0],
    ["Marvel: What If?", 1],
    ["What If Civil War", 2],
    ["Marvel What If", 3],
    ["Whatever", null],
  ])('puts %j at %j for "what if?"', (name, rank) => {
    expect(nameRank("what if?")(name)).toBe(rank);
  });
});
