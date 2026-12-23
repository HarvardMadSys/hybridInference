import { describe, expect, it } from 'vitest';
import { isAnomalous } from '../lib/anomaly';
import { daysBefore } from '../lib/costHistory';
import type { CostHistoryPoint } from '../types';

const TODAY = '2026-03-03';

/** A history from the spend of each day, by how many days before today it was. */
function history(costs: Record<number, number>): CostHistoryPoint[] {
  return Object.entries(costs)
    .map(([ago, cost]) => ({
      day: daysBefore(TODAY, Number(ago)),
      cost_usd: String(cost),
      requests: 1,
    }))
    .sort((a, b) => a.day.localeCompare(b.day));
}

describe('isAnomalous', () => {
  it('flags exactly 5x today: the threshold is inclusive', () => {
    expect(isAnomalous(history({ 0: 5, 1: 1, 2: 1, 3: 1 }), TODAY)).toBe(true);
    // The average of these is 0.20000000000000004 in floating point.
    expect(isAnomalous(history({ 0: 1, 1: 0.3, 2: 0.2, 3: 0.1 }), TODAY)).toBe(true);
    expect(isAnomalous(history({ 0: 4.99, 1: 1, 2: 1, 3: 1 }), TODAY)).toBe(false);
  });

  it('compares with all 7 days before today, and none earlier', () => {
    expect(isAnomalous(history({ 0: 3, 1: 0.5, 6: 0.5, 7: 0.5 }), TODAY)).toBe(true);
    expect(isAnomalous(history({ 0: 3, 1: 0.5, 7: 0.5, 8: 0.5 }), TODAY)).toBe(false);
    expect(isAnomalous(history({ 0: 3, 1: 0.5, 2: 0.5, 3: 0.5, 8: 100 }), TODAY)).toBe(true);
  });

  it('averages over the days that have an entry, a zero one included', () => {
    expect(isAnomalous(history({ 0: 5, 1: 1.5, 2: 1.5, 3: 0 }), TODAY)).toBe(true);
    expect(isAnomalous(history({ 0: 5, 1: 1.5, 2: 1.5, 3: 1.5 }), TODAY)).toBe(false);
  });

  it('does not flag below $1 floor', () => {
    // 19.8x the average, but below the floor
    expect(isAnomalous(history({ 0: 0.99, 1: 0.05, 2: 0.05, 3: 0.05 }), TODAY)).toBe(false);
  });

  it('takes the floor in US dollars on a ledger in another currency', () => {
    const points = history({ 0: 0.5, 1: 0.05, 2: 0.05, 3: 0.05 }).map((point) => ({
      ...point,
      currency: 'CNY' as const,
      cost: String(Number(point.cost_usd) * 7),
    }));
    // ¥3.50 today is $0.50.
    expect(isAnomalous(points, TODAY)).toBe(false);
    points[points.length - 1] = { ...points[points.length - 1], cost_usd: '1', cost: '7' };
    expect(isAnomalous(points, TODAY)).toBe(true);
  });

  it('does not flag fewer than 3 days of history, or a day without spend', () => {
    expect(isAnomalous(history({ 0: 100, 1: 1, 2: 1 }), TODAY)).toBe(false);
    expect(isAnomalous(history({ 1: 1, 2: 1, 3: 1 }), TODAY)).toBe(false);
    expect(isAnomalous([], TODAY)).toBe(false);
  });

  it('does not flag when prior average is zero', () => {
    expect(isAnomalous(history({ 0: 10, 1: 0, 2: 0, 3: 0, 4: 0 }), TODAY)).toBe(false);
  });
});
