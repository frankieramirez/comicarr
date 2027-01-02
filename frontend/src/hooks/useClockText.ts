// Copyright (C) 2025–2026 Comicarr contributors

import { useSyncExternalStore } from "react";

/** How often the minute is checked. A sleeping computer misses ticks. */
const TICK_MS = 5_000;

const thisMinute = () => new Date().setSeconds(0, 0);

const readers = new Set<() => void>();
let timer: ReturnType<typeof setInterval> | undefined;
let minute = 0;

function tick() {
  if (minute === thisMinute()) return;
  minute = thisMinute();
  for (const reader of readers) reader();
}

function subscribe(reader: () => void): () => void {
  readers.add(reader);
  timer ??= setInterval(tick, TICK_MS);
  return () => {
    readers.delete(reader);
    if (readers.size > 0) return;
    clearInterval(timer);
    timer = undefined;
  };
}

/**
 * Text that follows the clock to the minute, such as "12m ago". Every reader
 * shares one timer, and renders again only when its own text changes.
 */
export function useClockText<T extends string | undefined>(
  text: (now: Date) => T,
): T {
  const read = () => text(new Date(thisMinute()));
  return useSyncExternalStore(subscribe, read, read);
}
