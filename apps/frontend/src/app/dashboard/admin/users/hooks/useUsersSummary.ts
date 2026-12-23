'use client';

import { useMoney } from '@/lib/hooks/useMoney';
import { useQuery } from '@tanstack/react-query';
import { getUsersSummary } from '@/lib/api/admin';

const THIRTY_S = 30 * 1000;

export const USERS_SUMMARY_QUERY_KEY = ['admin', 'users', 'summary'] as const;

export function useUsersSummary() {
  const { currency } = useMoney();
  return useQuery({
    queryKey: [...USERS_SUMMARY_QUERY_KEY, currency],
    queryFn: getUsersSummary,
    staleTime: THIRTY_S,
  });
}
