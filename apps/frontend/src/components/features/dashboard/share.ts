/** `part / whole` within [0, 1]; 0 when there is no whole. */
export function share(part: number, whole: number): number {
  return whole > 0 ? Math.min(Math.max(part / whole, 0), 1) : 0;
}
