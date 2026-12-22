'use client';

import { useQuery, type QueryKey } from '@tanstack/react-query';

const FIVE_MIN = 5 * 60 * 1000;

// Backend bulk endpoints cap at 200 user_ids per request.
const CHUNK_SIZE = 200;

function chunkArray<T>(arr: T[], size: number): T[][] {
  const chunks: T[][] = [];
  for (let i = 0; i < arr.length; i += size) {
    chunks.push(arr.slice(i, i + size));
  }
  return chunks;
}

/**
 * Shared TanStack Query helper for bulk admin user lookups that accept up to
 * 200 user IDs per request and return a per-user map.
 */
export function useBulkUserQuery<T>({
  userIds,
  queryKey,
  fetchChunk,
  enabled = true,
}: {
  userIds: string[];
  queryKey: (sortedKey: string) => QueryKey;
  fetchChunk: (chunk: string[]) => Promise<Record<string, T>>;
  enabled?: boolean;
}) {
  // Stable cache key: sort ids so order doesn't matter.
  const sortedKey = [...userIds].sort().join(',');
  return useQuery<Record<string, T>>({
    queryKey: queryKey(sortedKey),
    queryFn: async () => {
      if (userIds.length === 0) return {};
      // Chunk into groups of ≤200 to stay within the backend limit, then merge.
      const chunks = chunkArray(userIds, CHUNK_SIZE);
      const results = await Promise.all(chunks.map((chunk) => fetchChunk(chunk)));
      return Object.assign({}, ...results);
    },
    enabled: enabled && userIds.length > 0,
    staleTime: FIVE_MIN,
  });
}
