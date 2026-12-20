'use client';

import { getBulkAskQuestionFractions } from '@/lib/api/admin';
import type { UserAskQuestionFraction } from '@/lib/api/admin';
import { useBulkUserQuery } from './useBulkUserQuery';

export function useBulkAskQuestionFractions(userIds: string[], enabled = true) {
  return useBulkUserQuery<UserAskQuestionFraction>({
    userIds,
    queryKey: (key) => ['admin', 'users', 'ask-question-fractions', 'bulk', key],
    fetchChunk: async (chunk) => (await getBulkAskQuestionFractions(chunk)).fractions,
    enabled,
  });
}
