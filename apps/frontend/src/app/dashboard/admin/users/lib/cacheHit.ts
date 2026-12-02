// The admin Users table's approximate prompt-cache hit ratio: the share of a
// user's all-time input tokens that a provider read from its prompt cache.
//
// Approximate because a request whose provider reports no cache count adds its
// input tokens and no cache reads, so the ratio can only read low.

/** Cache reads over input tokens; null with no input tokens to divide by. */
export function cacheHitRatio(
  cacheRead: number | null | undefined,
  input: number | null | undefined,
): number | null {
  if (cacheRead == null || input == null || input <= 0) return null;
  return cacheRead / input;
}

/**
 * A ratio as a whole percentage. A sliver of hits reads "<1%" rather than
 * "0%", and nearly all of them ">99%" rather than "100%".
 */
export function formatHitRatio(ratio: number): string {
  if (ratio > 0 && ratio < 0.01) return '<1%';
  if (ratio > 0.99 && ratio < 1) return '>99%';
  return `${Math.round(ratio * 100)}%`;
}
