import {
  useCallback,
  useLayoutEffect,
  useRef,
  useState,
  type FocusEvent,
} from "react";

/** How far past the visible area blocks stay rendered. */
const OVERSCAN_PX = 600;

/**
 * Browsers with scroll anchoring hold the view still when a block above it
 * turns out taller than the space it had. Safari has none, so the hook does it.
 */
const anchorsScroll = () => CSS.supports("overflow-anchor", "auto");

/**
 * Which blocks of a long list to render: the ones near the visible area.
 *
 * `blocksRef` goes on an element whose only children are the blocks, rendered
 * or not. The first and last blocks always render, so Tab still enters the
 * list at its two ends, and so do the block that last had focus and its
 * neighbours, so focus survives scrolling and Tab carries on from it.
 */
export function useRowWindow(blockCount: number) {
  const blocksRef = useRef<HTMLDivElement>(null);
  const [near, setNear] = useState({ first: 0, last: 1 });
  const [focused, setFocused] = useState<number | null>(null);
  const anchor = useRef<{
    scroller: Element;
    block: Element;
    /** The block's place in the scrolled content, wherever that is scrolled. */
    offset: number;
  }>(null);

  useLayoutEffect(() => {
    const held = anchor.current;
    anchor.current = null;
    if (!held) return;
    const { scroller, block, offset } = held;
    const moved =
      block.getBoundingClientRect().top + scroller.scrollTop - offset;
    if (moved) scroller.scrollTop += moved;
  }, [near]);

  useLayoutEffect(() => {
    const blocks = blocksRef.current;
    if (!blocks) return;
    const holdsView = !anchorsScroll();
    const update = (scroller?: Element) => {
      let first = -1;
      let last = -1;
      anchor.current = null;
      for (let index = 0; index < blocks.children.length; index += 1) {
        const box = blocks.children[index].getBoundingClientRect();
        if (box.bottom < -OVERSCAN_PX) continue;
        if (box.top > window.innerHeight + OVERSCAN_PX) break;
        if (first === -1) first = index;
        last = index;
        if (holdsView && scroller && !anchor.current && box.top >= 0)
          anchor.current = {
            scroller,
            block: blocks.children[index],
            offset: box.top + scroller.scrollTop,
          };
      }
      setNear((current) =>
        current.first === first && current.last === last
          ? current
          : { first, last },
      );
    };
    // Scroll events do not bubble, and which ancestor scrolls depends on the
    // layout, so listen for all of them on the way down.
    const onScroll = (event: Event) => {
      const scroller =
        event.target === document ? document.scrollingElement : event.target;
      if (scroller instanceof Element && scroller.contains(blocks))
        update(scroller);
    };
    const onResize = () => update();
    const observer = new ResizeObserver(onResize);
    observer.observe(blocks);
    document.addEventListener("scroll", onScroll, {
      capture: true,
      passive: true,
    });
    window.addEventListener("resize", onResize);
    update();
    return () => {
      observer.disconnect();
      document.removeEventListener("scroll", onScroll, { capture: true });
      window.removeEventListener("resize", onResize);
    };
  }, [blockCount]);

  const onFocus = useCallback((event: FocusEvent<HTMLDivElement>) => {
    const index = Array.from(event.currentTarget.children).findIndex((block) =>
      block.contains(event.target),
    );
    // A row's menu is a portal: its focus events arrive here from outside.
    if (index !== -1) setFocused(index);
  }, []);

  const isRendered = (index: number) =>
    index === 0 ||
    index === blockCount - 1 ||
    (index >= near.first && index <= near.last) ||
    (focused !== null && Math.abs(index - focused) <= 1);

  return { blocksRef, onFocus, isRendered };
}
