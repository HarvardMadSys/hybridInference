import { describe, expect, it } from 'vitest';
import { cacheHitRatio, formatHitRatio } from './cacheHit';

describe('cacheHitRatio', () => {
  it('is the share of the input read from a cache', () => {
    expect(cacheHitRatio(750, 1000)).toBe(0.75);
    expect(cacheHitRatio(0, 1000)).toBe(0);
  });

  it('is null with no input to divide by, or a total not loaded', () => {
    expect(cacheHitRatio(0, 0)).toBeNull();
    expect(cacheHitRatio(null, 1000)).toBeNull();
    expect(cacheHitRatio(5, undefined)).toBeNull();
  });

  it('is null rather than above 100% when the reads exceed the input', () => {
    expect(cacheHitRatio(1000, 1000)).toBe(1);
    expect(cacheHitRatio(4500, 1000)).toBeNull();
  });
});

describe('formatHitRatio', () => {
  it('rounds to a whole percentage', () => {
    expect(formatHitRatio(0.834)).toBe('83%');
    expect(formatHitRatio(0)).toBe('0%');
    expect(formatHitRatio(1)).toBe('100%');
  });

  it('never rounds a sliver of hits to 0% or nearly all of them to 100%', () => {
    expect(formatHitRatio(0.004)).toBe('<1%');
    expect(formatHitRatio(0.996)).toBe('>99%');
  });
});
