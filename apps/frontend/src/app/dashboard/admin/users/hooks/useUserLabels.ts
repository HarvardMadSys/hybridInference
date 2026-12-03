'use client';

import { useQuery } from '@tanstack/react-query';
import { getBulkUserLabels, type UserLabels } from '@/lib/api/admin';

const FIVE_MIN = 5 * 60 * 1000;

// The backend takes at most 200 user_ids per request.
const CHUNK_SIZE = 200;

/** The page's accounts' model-written labels (Users → Portraits); not user tags. */
export function useBulkUserLabels(userIds: string[], enabled = true) {
  const key = [...userIds].sort().join(',');
  return useQuery<Record<string, UserLabels>>({
    queryKey: ['admin', 'users', 'labels', 'bulk', key],
    queryFn: async () => {
      if (userIds.length === 0) return {};
      const chunks: string[][] = [];
      for (let i = 0; i < userIds.length; i += CHUNK_SIZE) {
        chunks.push(userIds.slice(i, i + CHUNK_SIZE));
      }
      const results = await Promise.all(chunks.map((chunk) => getBulkUserLabels(chunk)));
      return Object.assign({}, ...results.map((r) => r.labels));
    },
    enabled: enabled && userIds.length > 0,
    staleTime: FIVE_MIN,
  });
}
