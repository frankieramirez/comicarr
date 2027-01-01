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

/** A name without spaces and marks, so "Spider-Man" and "spider man" are equal. */
export const joinedName = (text: string) => words(text).join("");

/**
 * A test for the names that `typed` finds: those that have it as typed, and those
 * where it starts at a word when spaces, marks and accents are left out.
 */
export function nameSearch(
  typed: string,
): (name: string | number | null | undefined) => boolean {
  const query = typed.trim().toLowerCase();
  const joined = joinedName(query);
  return (name) => {
    const text = String(name ?? "");
    if (text.toLowerCase().includes(query)) return true;
    if (!joined) return false;
    const parts = words(text);
    return parts.some((_, at) => parts.slice(at).join("").startsWith(joined));
  };
}
