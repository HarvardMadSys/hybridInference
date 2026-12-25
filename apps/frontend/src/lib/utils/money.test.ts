import { describe, expect, it, vi } from 'vitest';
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

  it('builds one formatter for all amounts that are written alike', () => {
    const NumberFormat = Intl.NumberFormat;
    function construct(locales?: Intl.LocalesArgument, options?: Intl.NumberFormatOptions) {
      return new NumberFormat(locales, options);
    }
    const build = vi.spyOn(Intl, 'NumberFormat').mockImplementation(construct);
    const written = Array.from({ length: 50 }, (_, i) => [
      formatMoney(i + 0.25, 'USD', 'en-US', { maximumFractionDigits: 2 }),
      formatMoney(i + 0.25, 'USD', 'en-US', { maximumFractionDigits: 3, minimumFractionDigits: 3 }),
    ]);
    const built = build.mock.calls.length;
    build.mockRestore();

    expect(written[7]).toEqual(['$7.25', '$7.250']);
    expect(built).toBe(2);
  });
});
