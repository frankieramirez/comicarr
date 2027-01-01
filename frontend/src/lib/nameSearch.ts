type Name = string | number | null | undefined;

/** The words of a name as people type them: no accents, no apostrophes, "&" as "and". */
function words(text: string): string[] {
  const plain = text.normalize("NFKD").replace(/[\p{M}'’]/gu, "");
  return (
    plain
      .replace(/&/g, " and ")
      .toLowerCase()
      .match(/[\p{L}\p{N}]+/gu) ?? []
  );
}

interface Spelling {
  lower: string;
  /** Without spaces and marks, so "Spider-Man" and "spider man" are equal. */
  joined: string;
  /** Where each word begins in `joined`. */
  starts: number[];
}

// Every key press asks about the same names, and taking one apart is the slow part.
const SPELLINGS_KEPT = 50_000;
const spellings = new Map<string, Spelling>();

function spellingOf(text: string): Spelling {
  const kept = spellings.get(text);
  if (kept) return kept;
  const starts: number[] = [];
  let joined = "";
  for (const word of words(text)) {
    starts.push(joined.length);
    joined += word;
  }
  const spelling = { lower: text.toLowerCase(), joined, starts };
  if (spellings.size >= SPELLINGS_KEPT) spellings.clear();
  spellings.set(text, spelling);
  return spelling;
}

/**
 * How well a name fits `typed`, lower is better: 0 starts with it as typed, 1 has
 * it as typed, 2 starts with it when spaces, marks and accents are left out, 3 has
 * a later word that does. Null when the name does not fit.
 */
export function nameRank(typed: string): (name: Name) => number | null {
  const query = typed.trim().toLowerCase();
  const joined = words(query).join("");
  return (name) => {
    const spelling = spellingOf(String(name ?? ""));
    const typedAt = spelling.lower.indexOf(query);
    if (typedAt >= 0) return typedAt === 0 ? 0 : 1;
    if (!joined) return null;
    let at = spelling.joined.indexOf(joined);
    while (at > 0 && !spelling.starts.includes(at))
      at = spelling.joined.indexOf(joined, at + 1);
    if (at < 0) return null;
    return at === 0 ? 2 : 3;
  };
}

/** A test for the names that fit `typed` in any of the ways of `nameRank`. */
export function nameSearch(typed: string): (name: Name) => boolean {
  const rank = nameRank(typed);
  return (name) => rank(name) !== null;
}
