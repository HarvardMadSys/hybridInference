'use client';

import { useEffect, useState } from 'react';

/**
 * Whether React has attached its handlers. An auth form keeps its secret
 * fields and submit disabled until then, so a native submit made before
 * hydration never carries a password to the server.
 */
export function useHydrated(): boolean {
  const [hydrated, setHydrated] = useState(false);
  useEffect(() => setHydrated(true), []);
  return hydrated;
}
