'use client';

import { getBulkTurnAverages } from '@/lib/api/admin';
import type { UserTurnAverages } from '@/lib/api/admin';
import { useBulkUserQuery } from './useBulkUserQuery';

export function useBulkTurnAverages(userIds: string[], enabled = true) {
  return useBulkUserQuery<UserTurnAverages>({
    userIds,
    queryKey: (key) => ['admin', 'users', 'turn-averages', 'bulk', key],
    fetchChunk: async (chunk) => (await getBulkTurnAverages(chunk)).averages,
    enabled,
  });
}
