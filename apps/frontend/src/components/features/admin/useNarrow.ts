'use client';

import { useEffect, useState } from 'react';

/** Whether the viewport is at most `maxWidth` CSS px wide. */
export function useNarrow(maxWidth = 639): boolean {
  // Read on the first render, so a phone never flashes the wide layout first.
  // Admin pages render on the client after sign-in, so this cannot mismatch.
  const [narrow, setNarrow] = useState(
    () =>
      typeof window !== 'undefined' &&
      typeof window.matchMedia === 'function' &&
      window.matchMedia(`(max-width: ${maxWidth}px)`).matches,
  );
  useEffect(() => {
    if (typeof window.matchMedia !== 'function') return undefined;
    const query = window.matchMedia(`(max-width: ${maxWidth}px)`);
    const update = () => setNarrow(query.matches);
    update();
    query.addEventListener('change', update);
    return () => query.removeEventListener('change', update);
  }, [maxWidth]);
  return narrow;
}
