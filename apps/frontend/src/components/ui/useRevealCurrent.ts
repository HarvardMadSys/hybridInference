import { useEffect } from 'react';

import { revealHorizontally } from './revealHorizontally';

/**
 * Keeps the current link of a row that scrolls sideways in view, on the first
 * load, after every navigation and when the row is resized: the link marked `aria-current="page"`.
 * Admin's tab bar and the Providers section control use it on a phone, where
 * neither fits the screen.
 */
export function useRevealCurrent(
  scrollerRef: { readonly current: HTMLElement | null },
  pathname: string,
): void {
  useEffect(() => {
    const scroller = scrollerRef.current;
    if (!scroller) return;
    const reveal = () => {
      const current = scroller.querySelector<HTMLElement>('[aria-current="page"]');
      if (current) revealHorizontally(scroller, current);
    };
    reveal();
    // A window narrowed on an open page can push the current link out of view.
    if (typeof ResizeObserver === 'undefined') return;
    const observer = new ResizeObserver(reveal);
    observer.observe(scroller);
    return () => observer.disconnect();
  }, [scrollerRef, pathname]);
}
