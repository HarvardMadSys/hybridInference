import { describe, expect, it } from 'vitest';

import { countText, exactText, forText, relativeTime, untilText } from './batchHealthText';

const NOW = 1_800_000_000;

describe('relativeTime', () => {
  it('says how far a time is from now, with the full date and time for a title', () => {
    expect(relativeTime(NOW - 3 * 86_400, NOW)).toEqual({
      text: '3 d ago',
      title: exactText(NOW - 3 * 86_400),
    });
    expect(relativeTime(NOW + 2 * 3600, NOW).text).toBe('in 2 h');
    expect(relativeTime(NOW - 40, NOW).text).toBe('40 s ago');
  });

  it('says "just now" within two seconds either way', () => {
    expect(relativeTime(NOW - 1, NOW).text).toBe('just now');
    expect(relativeTime(NOW + 1, NOW).text).toBe('just now');
  });

  it('never shows a clock time', () => {
    expect(relativeTime(NOW - 400 * 86_400, NOW).text).not.toMatch(/:\d\d/);
  });
});

describe('untilText', () => {
  it('says how long until a time ahead, and "soon" once it has come', () => {
    expect(untilText(NOW + 40, NOW)).toBe('in 40 s');
    expect(untilText(NOW + 120, NOW)).toBe('in 2 min');
    expect(untilText(NOW, NOW)).toBe('soon');
    expect(untilText(NOW - 30, NOW)).toBe('soon');
  });
});

describe('forText', () => {
  it('says how long a state has lasted', () => {
    expect(forText(NOW - 2 * 3600, NOW)).toBe('for 2 h');
    expect(forText(NOW - 42 * 60, NOW)).toBe('for 42 min');
  });
});

describe('countText', () => {
  it('names the unit, singular for one', () => {
    expect(countText(1, 'batch', 'batches')).toBe('1 batch');
    expect(countText(1192, 'request', 'requests')).toBe('1,192 requests');
    expect(countText(0, 'request', 'requests')).toBe('0 requests');
  });
});
