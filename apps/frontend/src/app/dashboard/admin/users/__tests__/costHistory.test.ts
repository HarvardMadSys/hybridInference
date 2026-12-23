import { describe, expect, it } from 'vitest';
import { daysBefore, trendCosts } from '../lib/costHistory';

const point = (day: string, cost: string) => ({ day, cost_usd: cost, requests: 1 });

describe('trendCosts', () => {
  it('has one value for each of the last 7 days, 0 for a day the history leaves out', () => {
    expect(
      trendCosts(
        [point('2026-02-24', '9'), point('2026-02-26', '2'), point('2026-03-02', '1.5')],
        '2026-03-03',
      ),
    ).toEqual([0, 2, 0, 0, 0, 1.5, 0]);
  });

  it('is empty when none of those days has an entry', () => {
    expect(trendCosts([], '2026-03-03')).toEqual([]);
    expect(trendCosts([point('2026-02-24', '9')], '2026-03-03')).toEqual([]);
  });

  it('gives the amounts in the ledger currency', () => {
    const native = { ...point('2026-03-03', '1'), currency: 'CNY' as const, cost: '7' };
    expect(trendCosts([native], '2026-03-03')).toEqual([0, 0, 0, 0, 0, 0, 7]);
  });
});

describe('daysBefore', () => {
  it('counts back over a month and a year', () => {
    expect(daysBefore('2026-03-03', 7)).toBe('2026-02-24');
    expect(daysBefore('2026-01-01', 1)).toBe('2025-12-31');
  });
});
