'use client';

import { getBulkAutomationScores } from '@/lib/api/admin';
import type { UserAutomationScore } from '@/lib/api/admin';
import { useBulkUserQuery } from './useBulkUserQuery';

/**
 * Bulk automation scores for the current page of users. Gated behind `enabled`
 * so the (comparatively expensive) scoring only runs when the admin clicks the
 * "Score automation" button, not on every page load.
 */
export function useBulkAutomationScores(userIds: string[], days = 30, enabled = false) {
  return useBulkUserQuery<UserAutomationScore>({
    userIds,
    queryKey: (key) => ['admin', 'users', 'automation-scores', 'bulk', days, key],
    fetchChunk: async (chunk) => (await getBulkAutomationScores(chunk, days)).scores,
    enabled,
  });
}
