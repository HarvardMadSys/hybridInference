/**
 * How long, in milliseconds, a streamed reply of `length` characters waits
 * between two draws. Each draw parses the whole reply as Markdown again, so a
 * long one is drawn less often than once a frame.
 */
export function drawInterval(length: number): number {
  return length < 2000 ? 0 : Math.min(150, length / 50);
}
