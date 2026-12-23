'use client';

import dynamic from 'next/dynamic';
import { useEffect } from 'react';
import { getPerformanceMetrics } from '@/lib/api/admin';
import { ComputedAt } from '@/components/features/admin/ComputedAt';
import { PerformanceMetricsCards } from '@/components/features/admin/PerformanceMetricsCards';
import { useRefreshedAdminView } from '@/components/features/admin/useRefreshedAdminView';

// Carries the recharts bundle; the percentiles below need not wait for it.
const ProviderPerformanceTab = dynamic(
  () =>
    import('@/app/dashboard/admin/ProviderPerformanceTab').then((m) => m.ProviderPerformanceTab),
  { ssr: false, loading: () => <div className="text-sm text-gray-500">Loading…</div> },
);

export function PerformanceTab() {
  const {
    data,
    busy: perfMetricsLoading,
    error,
    load: loadPerformanceMetrics,
  } = useRefreshedAdminView(getPerformanceMetrics);

  useEffect(() => {
    void loadPerformanceMetrics();
  }, [loadPerformanceMetrics]);

  return (
    <div className="mt-5 space-y-6">
      <ProviderPerformanceTab />
      <div>
        <div className="mb-2 flex flex-wrap items-start justify-between gap-x-4 gap-y-2">
          <div>
            <h2 className="text-[14px] font-semibold text-gray-900">Performance metrics</h2>
            <p className="text-[11px] text-gray-500">
              Prompt/response length, time-to-first-token, and decode throughput distributions.
            </p>
          </div>
          <div className="flex shrink-0 items-center gap-2">
            <ComputedAt at={data?.generated_at} refreshing={data?.refreshing} />
            {perfMetricsLoading && (
              <span className="h-4 w-4 shrink-0 animate-spin rounded-full border-2 border-gray-200 border-t-gray-900" />
            )}
            <button
              type="button"
              onClick={() => void loadPerformanceMetrics(true)}
              disabled={perfMetricsLoading}
              className="rounded-lg border border-gray-200 bg-white px-3 py-2 text-[13px] text-gray-600 hover:bg-gray-50 disabled:opacity-50"
            >
              Refresh
            </button>
          </div>
        </div>
        <PerformanceMetricsCards
          windows={data?.windows ?? []}
          busy={perfMetricsLoading}
          error={error}
        />
      </div>
    </div>
  );
}
