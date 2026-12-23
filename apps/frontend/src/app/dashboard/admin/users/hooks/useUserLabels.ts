'use client';

import { getBulkUserLabels, type UserLabels } from '@/lib/api/admin';
import { useBulkUserQuery } from './useBulkUserQuery';

/** The page's accounts' model-written labels (Users → Portraits); not user tags. */
export function useBulkUserLabels(userIds: string[], enabled = true) {
  return useBulkUserQuery<UserLabels>({
    userIds,
    queryKey: (key) => ['admin', 'users', 'labels', 'bulk', key],
    fetchChunk: async (chunk) => (await getBulkUserLabels(chunk)).labels,
    enabled,
  });
}
