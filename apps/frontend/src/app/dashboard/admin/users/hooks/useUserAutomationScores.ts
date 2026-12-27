'use client';

import type { RowScore } from '@/report-ui/contract';
import { useReports } from '@/report-ui/useReports';
import { useBulkUserQuery } from './useBulkUserQuery';

/** Scoring is expensive and runs only after an administrator requests it. */
export function useBulkAutomationScores(userIds: string[], enabled = false) {
  const { automation } = useReports();
  const query = useBulkUserQuery<RowScore>({
    userIds,
    queryKey: (key) => ['admin', 'users', 'automation-scores', 'bulk', key],
    fetchChunk: async (chunk) => (automation ? automation.scores(chunk) : {}),
    enabled: !!automation && enabled,
  });
  // A disabled query may still hold values from the previous site configuration.
  return automation ? query : { ...query, data: undefined };
}
