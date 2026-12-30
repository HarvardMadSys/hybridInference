import { afterEach, describe, expect, it, vi } from 'vitest';

import { revealHorizontally } from './revealHorizontally';

describe('revealHorizontally', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  function box(left: number, width: number) {
    return { left, right: left + width, width, top: 0, bottom: 20, height: 20 } as DOMRect;
  }

  function scrollerWith(scrollLeft: number) {
    return {
      clientWidth: 300,
      scrollLeft,
      getBoundingClientRect: () => box(0, 300),
    } as unknown as HTMLElement;
  }

  function itemWith(left: number, width: number) {
    return {
      getBoundingClientRect: () => box(left, width),
    } as unknown as HTMLElement;
  }

  it('scrolls the row, not the page, until the tab is visible', () => {
    const scrollTo = vi.fn();
    vi.stubGlobal('window', { scrollTo });
    const scroller = scrollerWith(0);
    // 700px into the row, off the right edge of a 300px-wide scroller.
    const item = itemWith(700, 80);

    revealHorizontally(scroller, item);

    expect(scroller.scrollLeft).toBe(700 + 80 - 300 + 40);
    expect(scrollTo).not.toHaveBeenCalled();
  });

  it('scrolls back for a tab left of the visible part and leaves a visible one alone', () => {
    const scroller = scrollerWith(400);
    // On screen at -350, i.e. 50px into the row.
    revealHorizontally(scroller, itemWith(-350, 60));
    expect(scroller.scrollLeft).toBe(10);

    const visible = scrollerWith(100);
    revealHorizontally(visible, itemWith(20, 60));
    expect(visible.scrollLeft).toBe(100);
  });
});
