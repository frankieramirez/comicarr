import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type Dispatch,
  type RefCallback,
  type SetStateAction,
} from "react";
import { useLocation } from "react-router-dom";

/**
 * What each visited history entry looked like when it was left. A new visit is
 * a new entry, so only Back and Forward find anything here. It lives as long as
 * the tab: a reload starts at the top.
 */
const places = new Map<string, unknown>();

function usePlaceId(name: string): string {
  const { key, pathname, hash } = useLocation();
  return `${key} ${pathname}${hash} ${name}`;
}

/** `useState` that Back and Forward bring back. A null name keeps nothing. */
export function useHistoryState<T>(
  name: string | null,
  initial: T,
): [T, Dispatch<SetStateAction<T>>] {
  const id = usePlaceId(name ?? "");
  const saved = (fallback: T): T =>
    name !== null && places.has(id) ? (places.get(id) as T) : fallback;
  const [held, setHeld] = useState(() => ({ id, value: saved(initial) }));
  let { value } = held;
  // The same page can move to another entry without being mounted again.
  if (held.id !== id) {
    value = saved(value);
    setHeld({ id, value });
  }
  useEffect(() => {
    if (name !== null) places.set(id, value);
  }, [name, id, value]);

  const setValue = useCallback((next: SetStateAction<T>) => {
    setHeld((current) => ({
      ...current,
      value:
        typeof next === "function"
          ? (next as (value: T) => T)(current.value)
          : next,
    }));
  }, []);
  return [value, setValue];
}

/**
 * A ref for a scroll area that Back and Forward return to where it was. It
 * moves before the browser paints, so the top of the list never shows first.
 * Pass `ready` false while the area holds a placeholder instead of its rows.
 * A pager calls `toTop` before it opens another page. Only the press of its
 * button does that: a refresh, or a page that ends, never moves the list.
 */
export function useHistoryScroll(
  name: string,
  ready = true,
): RefCallback<HTMLElement> & { toTop: () => void } {
  const id = usePlaceId(name);
  const place = useRef({
    id: "",
    area: null as HTMLElement | null,
    wanted: 0,
  });

  useLayoutEffect(() => {
    const now = place.current;
    if (now.id !== id) {
      now.id = id;
      now.wanted = (places.get(id) as number | undefined) ?? 0;
    }
    if (!now.wanted || !now.area || !ready) return;
    // A list that got shorter ends up at its end.
    now.area.scrollTop = now.wanted;
    // The layout may still settle before this frame, never after it.
    requestAnimationFrame(() => (now.wanted = 0));
  });

  return useMemo(() => {
    const attach = (area: HTMLElement | null) => {
      const now = place.current;
      now.area = area;
      if (!area) return;
      // The next page of a list starts at its top.
      if (now.id && !now.wanted) places.set(now.id, 0);
      const record = () => {
        places.set(now.id, area.scrollTop);
        now.wanted = 0;
      };
      area.addEventListener("scroll", record, { passive: true });
      return () => {
        now.area = null;
        area.removeEventListener("scroll", record);
      };
    };
    attach.toTop = () => {
      const now = place.current;
      now.wanted = 0;
      // The list may be gone before its scroll event, and come back later.
      places.set(now.id, 0);
      if (now.area) now.area.scrollTop = 0;
    };
    return attach;
  }, []);
}

/**
 * Something about this entry that is only known when a component goes. `read`
 * finds what an earlier visit wrote, and nothing from this one.
 */
export function useHistoryNote<T>(name: string): {
  read: () => T | undefined;
  write: (note: T) => void;
} {
  const id = usePlaceId(name);
  // Every navigation makes a new location object, also Back to the same entry.
  const visit = useLocation();
  return useMemo(
    () => ({
      read: () => {
        const kept = places.get(id) as { visit: unknown; note: T } | undefined;
        return kept && kept.visit !== visit ? kept.note : undefined;
      },
      write: (note) => void places.set(id, { visit, note }),
    }),
    [id, visit],
  );
}

/** For tests, which all start at the same history entry. */
export function forgetHistoryPlaces(): void {
  places.clear();
}
