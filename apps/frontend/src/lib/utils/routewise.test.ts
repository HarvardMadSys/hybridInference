import { describe, expect, it } from 'vitest';

import type { AdminRecentRequestItem } from '@/lib/api/admin';
import type { RecentRequestItem } from '@/lib/api/user';
import { formatRouteWiseDecision } from './routewise';

const baseRequest: AdminRecentRequestItem = {
  request_id: 'req-1',
  user_id: 'user-1',
  model_id: 'test-model',
  provider: 'openai',
  timestamp: '2026-05-13T00:00:00.000Z',
  batch_job_id: null,
  routewise: {
    selected_provider_type: 'on_demand',
    selected_provider: 'anthropic',
  },
};

const userRequest: RecentRequestItem = {
  request_id: 'req-2',
  model_id: 'test-model',
  provider: 'zhipu',
  timestamp: '2026-05-13T00:00:00.000Z',
  routewise: { selected_provider_type: 'quota', backup_won: false },
};

describe('formatRouteWiseDecision', () => {
  it('omits hedge state when hedging_triggered is missing', () => {
    expect(formatRouteWiseDecision(baseRequest)).toBe('on_demand: anthropic');
  });

  it("names a user's own row by its provider type and the row's provider", () => {
    expect(formatRouteWiseDecision(userRequest)).toBe('quota: zhipu');
    expect(
      formatRouteWiseDecision({
        ...userRequest,
        routewise: { selected_provider_type: 'concurrency', backup_won: true },
      }),
    ).toBe('concurrency: zhipu; backup won');
    expect(formatRouteWiseDecision({ ...userRequest, routewise: {} })).toBe('routewise: zhipu');
    expect(formatRouteWiseDecision({ ...userRequest, routewise: null })).toBeNull();
  });

  it('formats explicit hedge state', () => {
    expect(
      formatRouteWiseDecision({
        ...baseRequest,
        routewise: {
          ...baseRequest.routewise,
          hedging_triggered: true,
          hedge_backup_provider: 'openrouter',
        },
      }),
    ).toBe('on_demand: anthropic; hedge -> openrouter');

    expect(
      formatRouteWiseDecision({
        ...baseRequest,
        routewise: {
          ...baseRequest.routewise,
          hedging_triggered: false,
        },
      }),
    ).toBe('on_demand: anthropic; no hedge');
  });
});
