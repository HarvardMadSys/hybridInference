'use client';

import { useMoney } from '@/lib/hooks/useMoney';
import { getBulkCostHistory } from '@/lib/api/admin';
import type { CostHistoryPoint } from '../types';
import { useBulkUserQuery } from './useBulkUserQuery';

export function useBulkCostHistory(userIds: string[], days = 7, enabled = true) {
  const { currency } = useMoney();
  return useBulkUserQuery<CostHistoryPoint[]>({
    userIds,
    queryKey: (key) => ['admin', 'users', 'cost-history', 'bulk', key, days, currency],
    fetchChunk: async (chunk) => (await getBulkCostHistory(chunk, days)).histories,
    enabled,
  });
}
