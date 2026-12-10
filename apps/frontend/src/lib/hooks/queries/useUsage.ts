import { useMoney } from '@/lib/hooks/useMoney';
import { useQuery } from '@tanstack/react-query';
import { getUsage, getUsageActivity, type UsageActivityPeriod } from '@/lib/api/user';

export function useUsageStats(period: 'today' | 'month' | 'all' = 'today') {
  const { currency } = useMoney();
  return useQuery({
    queryKey: ['usage', 'stats', period, currency],
    queryFn: () => getUsage(period),
    staleTime: 2 * 60 * 1000, // 2 minutes
    refetchInterval: 5 * 60 * 1000, // Auto-refresh every 5 minutes
  });
}

/**
 * The account's usage day by day over the last 7 or 30 UTC days, and how its
 * requests ended. The gateway keeps an answer for a minute, so a refresh more
 * often than that would read the same figures.
 */
export function useUsageActivity(period: UsageActivityPeriod = '7d') {
  const { currency } = useMoney();
  return useQuery({
    queryKey: ['usage', 'activity', period, currency],
    queryFn: () => getUsageActivity(period),
    staleTime: 2 * 60 * 1000, // 2 minutes
    refetchInterval: 5 * 60 * 1000, // Auto-refresh every 5 minutes
  });
}
