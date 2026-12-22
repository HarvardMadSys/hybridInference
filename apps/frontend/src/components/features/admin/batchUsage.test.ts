import { describe, expect, it } from 'vitest';

import {
  durationText,
  estimatedFinish,
  sharePercent,
  summaryOutcomeCounts,
  usd,
  usdExact,
} from './batchUsage';

describe('usd', () => {
  it('shows every amount of a cent or more to the cent', () => {
    expect(usd(0)).toBe('$0.00');
    expect(usd(0.01)).toBe('$0.01');
    expect(usd(0.71)).toBe('$0.71');
    expect(usd(0.4249)).toBe('$0.42');
    expect(usd(4.12)).toBe('$4.12');
    expect(usd(1234.567)).toBe('$1,234.57');
  });

  it('shows a positive amount under a cent as less than one, never as nothing', () => {
    expect(usd(0.0012)).toBe('<$0.01');
    expect(usd(0.0099)).toBe('<$0.01');
  });
});

describe('usdExact', () => {
  it('gives the amount to the millionth, for a title', () => {
    expect(usdExact(0.0012)).toBe('$0.001200');
    expect(usdExact(0.71)).toBe('$0.710000');
  });
});

describe('sharePercent', () => {
  it('never rounds to 100% or 0% across a remainder', () => {
    expect(sharePercent(590_000, 592_445)).toBe('99.6%');
    expect(sharePercent(999_999, 1_000_000)).toBe('99.9%');
    expect(sharePercent(1, 1_000_000)).toBe('0.1%');
    expect(sharePercent(5, 5)).toBe('100%');
    expect(sharePercent(0, 5)).toBe('0%');
    expect(sharePercent(0, 0)).toBe('—');
  });
});

describe('summaryOutcomeCounts', () => {
  const usage = {
    batches: 1,
    active: 0,
    requests: 10,
    completed: 5,
    failed: 3,
    cancelled: 1,
    cost_usd: 0,
    prompt_tokens: 0,
    completion_tokens: 0,
    unknown_cost_attempts: 0,
    cached_tokens: 0,
    cache_unrecorded_batches: 0,
  };

  it('takes expired requests out of failed', () => {
    expect(summaryOutcomeCounts({ ...usage, expired: 2 })).toEqual({
      succeeded: 5,
      failed: 1,
      expired: 2,
      cancelled: 1,
      unfinished: 1,
      total: 10,
    });
  });
});

describe('estimatedFinish', () => {
  const now = 1_000_000;
  const running = {
    status: 'in_progress' as const,
    request_counts: { total: 100, completed: 30, failed: 5 },
    cancelled: 5,
    started_at: now - 400,
    expires_at: now + 86_400,
    paused_until: null,
  };

  it('gives no estimate without a pace or while not running', () => {
    const none = {
      ...running,
      request_counts: { total: 100, completed: 0, failed: 0 },
      cancelled: 0,
    };
    expect(estimatedFinish(none, now)).toBeNull();
    expect(estimatedFinish({ ...running, status: 'validating' }, now)).toBeNull();
    expect(estimatedFinish({ ...running, started_at: null }, now)).toBeNull();
    expect(estimatedFinish({ ...running, paused_until: now + 60 }, now)).toBeNull();
    const done = { ...running, request_counts: { total: 40, completed: 30, failed: 5 } };
    expect(estimatedFinish(done, now)).toBeNull();
  });
});

describe('durationText', () => {
  it('reads to the minute', () => {
    expect(durationText(20)).toBe('1 min');
    expect(durationText(45 * 60)).toBe('45 min');
    expect(durationText(2 * 3600)).toBe('2 h');
    expect(durationText(2 * 3600 + 5 * 60)).toBe('2 h 5 min');
    expect(durationText(3 * 86_400 + 4 * 3600 + 120)).toBe('3 d 4 h');
  });
});
