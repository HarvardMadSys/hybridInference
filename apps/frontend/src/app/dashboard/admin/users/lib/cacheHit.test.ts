import { describe, expect, it } from 'vitest';
import { formatHitRatio } from './cacheHit';

describe('formatHitRatio', () => {
  it('never rounds a sliver of hits to 0% or nearly all of them to 100%', () => {
    expect(formatHitRatio(0.004)).toBe('<1%');
    expect(formatHitRatio(0.996)).toBe('>99%');
  });
});
