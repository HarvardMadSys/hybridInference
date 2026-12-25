'use client';

import type { RowLabels } from '@/report-ui/contract';
import { useReports } from '@/report-ui/useReports';
import { useBulkUserQuery } from './useBulkUserQuery';

export function useBulkUserLabels(userIds: string[], enabled = true) {
  const { portraits } = useReports();
  const query = useBulkUserQuery<RowLabels>({
    userIds,
    queryKey: (key) => ['admin', 'users', 'labels', 'bulk', key],
    fetchChunk: async (chunk) => (portraits ? portraits.labels(chunk) : {}),
    enabled: !!portraits && enabled,
  });
  // A disabled query may still hold values from the previous site configuration.
  return portraits ? query : { ...query, data: undefined };
}
