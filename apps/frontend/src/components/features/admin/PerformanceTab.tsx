'use client';

import dynamic from 'next/dynamic';
import { useEffect } from 'react';
import { useAccountToast } from '@/lib/hooks/useAccountToast';
import {
  AdminMetricDistribution,
  AdminPerformanceMetricsWindow,
  getPerformanceMetrics,
} from '@/lib/api/admin';
import { ComputedAt } from '@/components/features/admin/ComputedAt';
import { formatLatency } from '@/components/features/console-shared/format';
import { useRefreshedAdminView } from '@/components/features/admin/useRefreshedAdminView';

// Carries the recharts bundle; the percentiles below need not wait for it.
const ProviderPerformanceTab = dynamic(
  () =>
    import('@/app/dashboard/admin/ProviderPerformanceTab').then((m) => m.ProviderPerformanceTab),
  { ssr: false, loading: () => <div className="text-sm text-gray-500">Loading…</div> },
);

function formatTokens(n: number): string {
  return Math.round(n).toLocaleString();
}

function formatThroughput(n: number): string {
  if (n >= 1000) {
    const k = n / 1000;
    return `${k.toFixed(n % 1000 === 0 ? 0 : 1)}k tok/s`;
  }
  if (n >= 100) return `${Math.round(n)} tok/s`;
  return `${n.toFixed(1)} tok/s`;
}

function PerformanceMetricsCard({ metric }: { metric: AdminPerformanceMetricsWindow }) {
  const rows: Array<{
    title: string;
    dist: AdminMetricDistribution;
    kind: 'tokens' | 'ms' | 'tps';
  }> = [
    { title: 'Prompt tokens', dist: metric.prompt_tokens, kind: 'tokens' },
    { title: 'Response tokens', dist: metric.completion_tokens, kind: 'tokens' },
    { title: 'TTFT', dist: metric.ttft_ms, kind: 'ms' },
    { title: 'Throughput', dist: metric.throughput_tps, kind: 'tps' },
  ];
  const formatValue = (v: number | null | undefined, kind: 'tokens' | 'ms' | 'tps'): string => {
    if (v == null) return '—';
    return kind === 'ms'
      ? formatLatency(v)
      : kind === 'tps'
        ? formatThroughput(v)
        : formatTokens(v);
  };
  return (
    <div className="rounded-xl border border-gray-200 bg-white px-3 py-2.5 shadow-sm">
      <div className="flex items-center justify-between">
        <div className="text-[12px] font-semibold text-gray-900">{metric.label}</div>
        <div className="text-[10px] text-gray-500">
          {formatWindowMinutes(metric.window_minutes)} window
        </div>
      </div>
      <table className="mt-2 w-full">
        <thead>
          <tr className="text-[10px] uppercase tracking-wider text-gray-500 font-medium">
            <th className="py-1 text-left">Metric</th>
            <th className="py-1 text-right">n</th>
            <th className="py-1 text-right">p50</th>
            <th className="py-1 text-right">p95</th>
            <th className="py-1 text-right">p99</th>
          </tr>
        </thead>
        <tbody className="divide-y divide-gray-100">
          {rows.map((row) => (
            <tr key={row.title}>
              <td className="py-1.5 text-[11px] text-gray-600">{row.title}</td>
              <td className="py-1.5 text-right text-[11px] tabular-nums text-gray-900 font-medium">
                {row.dist.count.toLocaleString()}
              </td>
              <td className="py-1.5 text-right text-[11px] tabular-nums text-gray-900 font-medium">
                {formatValue(row.dist.p50, row.kind)}
              </td>
              <td className="py-1.5 text-right text-[11px] tabular-nums text-gray-900 font-medium">
                {formatValue(row.dist.p95, row.kind)}
              </td>
              <td className="py-1.5 text-right text-[11px] tabular-nums text-gray-900 font-medium">
                {formatValue(row.dist.p99, row.kind)}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

/** 60 -> 1h, 1440 -> 1d, 10080 -> 7d; anything not a whole hour stays in minutes. */
export function formatWindowMinutes(minutes: number): string {
  if (minutes >= 1440 && minutes % 1440 === 0) return `${minutes / 1440}d`;
  if (minutes >= 60 && minutes % 60 === 0) return `${minutes / 60}h`;
  return `${minutes}m`;
}

export function PerformanceTab() {
  const toast = useAccountToast();
  const {
    data,
    busy: perfMetricsLoading,
    error,
    load: loadPerformanceMetrics,
  } = useRefreshedAdminView(getPerformanceMetrics);
  const perfMetrics = data?.windows ?? [];

  useEffect(() => {
    void loadPerformanceMetrics();
  }, [loadPerformanceMetrics]);

  useEffect(() => {
    if (error) toast.error(error);
  }, [error, toast]);

  return (
    <div className="mt-5 space-y-6">
      <ProviderPerformanceTab />
      <div>
        <div className="mb-2 flex flex-wrap items-start justify-between gap-x-4 gap-y-2">
          <div>
            <h2 className="text-[14px] font-semibold text-gray-900">Performance metrics</h2>
            <p className="text-[11px] text-gray-500">
              Prompt/response length, time-to-first-token, and inter-token latency distributions.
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
        {perfMetrics.length > 0 ? (
          <div className="grid gap-3 md:grid-cols-2">
            {perfMetrics.map((metric) => (
              <PerformanceMetricsCard key={metric.key} metric={metric} />
            ))}
          </div>
        ) : !perfMetricsLoading ? (
          <div className="rounded-xl border border-dashed border-gray-200 py-8 text-center">
            <p className="text-[13px] text-gray-500">No performance metrics available.</p>
          </div>
        ) : null}
      </div>
    </div>
  );
}
