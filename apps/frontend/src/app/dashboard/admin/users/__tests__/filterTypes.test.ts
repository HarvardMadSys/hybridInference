import { describe, expect, it } from 'vitest';
import { DEFAULT_FILTER_STATE, filterStateFromUrl, filterStateToUrl } from '../lib/filterTypes';

describe('filterStateFromUrl / filterStateToUrl', () => {
  it('round-trips a populated state', () => {
    const state = {
      ...DEFAULT_FILTER_STATE,
      status: 'active' as const,
      search: 'alice',
      sortBy: 'cost_today' as const,
      minCostToday: 10,
      quotaState: 'near' as const,
      provider: 'anthropic',
      anomaly: true,
      tag: 'unattended',
      role: 'admin' as const,
      view: null,
    };
    const url = filterStateToUrl(state);
    const parsed = filterStateFromUrl(new URLSearchParams(url));
    expect(parsed).toEqual(state);
  });

  it('round-trips the service-account filter', () => {
    const url = filterStateToUrl({ ...DEFAULT_FILTER_STATE, serviceAccount: true });
    expect(url).toBe('service_account=true');
    expect(filterStateFromUrl(new URLSearchParams(url)).serviceAccount).toBe(true);
    expect(filterStateFromUrl(new URLSearchParams('service_account=no')).serviceAccount).toBeNull();
  });
});

describe('currency-bound amount filters', () => {
  it('round-trips a CNY threshold and refuses it in USD', () => {
    const params = new URLSearchParams(
      filterStateToUrl({ ...DEFAULT_FILTER_STATE, minCostToday: 5 }, 'CNY'),
    );
    expect(params.get('currency')).toBe('CNY');
    expect(filterStateFromUrl(params, 'CNY').minCostToday).toBe(5);
    expect(filterStateFromUrl(params, 'USD').minCostToday).toBeNull();
  });
});
