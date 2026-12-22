import { describe, expect, it } from 'vitest';
import { formatMoney, moneyAmount } from './money';

describe('native accounting amounts', () => {
  it('never relabels a legacy USD value as CNY when the native field is absent', () => {
    expect(moneyAmount({ currency: 'CNY', cost_usd: 9 }, 'cost')).toBeNull();
    expect(moneyAmount({ currency: 'CNY', cost: null, cost_usd: 9 }, 'cost')).toBeNull();
  });

  it('keeps request precision in either interface language', () => {
    expect(formatMoney(0.003, 'CNY', 'zh-CN')).toBe('¥0.003');
    expect(formatMoney(0.003, 'USD', 'en-US')).toBe('$0.003');
  });
});
