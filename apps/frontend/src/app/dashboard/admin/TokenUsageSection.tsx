'use client';

import { useEffect, useMemo, useState } from 'react';
import {
  AdminMetricDistribution,
  AdminPerformanceMetricsWindow,
  ProviderTokenUsageResponse,
  ProviderTokenUsageRow,
  TokenUsageRange,
  getProviderTokenUsage,
  getPerformanceMetrics,
} from '@/lib/api/admin';
import { formatWindowMinutes } from '@/components/features/admin/PerformanceTab';
import { ComputedAt } from '@/components/features/admin/ComputedAt';
import { ModelTokenTable } from '@/components/features/console-shared/ModelTokenTable';
import { useRefreshedAdminView } from '@/components/features/admin/useRefreshedAdminView';
import { useMoney } from '@/lib/hooks/useMoney';
import { getErrorMessage } from '@/lib/utils/errors';

const compact = new Intl.NumberFormat('en-US', {
  notation: 'compact',
  maximumFractionDigits: 1,
});

function fmtCount(n: number): string {
  return n >= 10_000 ? compact.format(n) : n.toLocaleString();
}

function fmtUtcHour(iso: string): string {
  const d = new Date(iso);
  return `${String(d.getUTCHours()).padStart(2, '0')}:00 UTC`;
}

function fmtUtcRange(fromIso: string, toIso: string): string {
  const from = new Date(fromIso);
  const to = new Date(toIso);
  const fmt = (d: Date) =>
    `${String(d.getUTCHours()).padStart(2, '0')}:${String(d.getUTCMinutes()).padStart(2, '0')}`;
  return `${fmt(from)}–${fmt(to)} UTC`;
}

// For ordering only, and approximate: cached tokens are part of the input, but
// providers differ on whether the output includes the reasoning tokens.
function rowTotal(r: ProviderTokenUsageRow): number {
  return r.input_tokens + Math.max(r.output_tokens, r.reasoning_tokens);
}

function groupByProvider(
  rows: ProviderTokenUsageRow[],
): { provider: string; label: string; rows: ProviderTokenUsageRow[]; total: number }[] {
  const buckets = new Map<string, ProviderTokenUsageRow[]>();
  for (const r of rows) {
    const arr = buckets.get(r.provider) ?? [];
    arr.push(r);
    buckets.set(r.provider, arr);
  }
  const out: { provider: string; label: string; rows: ProviderTokenUsageRow[]; total: number }[] =
    [];
  for (const [provider, providerRows] of buckets) {
    const total = providerRows.reduce((acc, r) => acc + rowTotal(r), 0);
    // A relabelled route (models.yaml `provider_display_name:`) shows its name
    // with the raw label kept alongside, since that label is what api_logs and
    // the other provider tabs are keyed on.
    const displayName = providerRows.find((r) => r.provider_display_name)?.provider_display_name;
    const label =
      displayName && displayName !== provider ? `${displayName} · ${provider}` : provider;
    out.push({ provider, label, rows: providerRows, total });
  }
  out.sort((a, b) => b.total - a.total);
  return out;
}

/** Token totals per provider and model; the Analytics overview picks the range. */
export function TokenUsageSection({ range }: { range: TokenUsageRange }) {
  const money = useMoney();
  const [data, setData] = useState<ProviderTokenUsageResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  // The overview's period buttons can be clicked faster than the server
  // answers: a superseded range must not land its rows, or clear `loading`,
  // over the one now selected.
  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    setError(null);
    (async () => {
      try {
        const resp = await getProviderTokenUsage(range);
        if (!cancelled) setData(resp);
      } catch (exc) {
        if (!cancelled) setError(getErrorMessage(exc));
      } finally {
        if (!cancelled) setLoading(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [range]);

  const groups = useMemo(() => groupByProvider(data?.rows ?? []), [data]);
  const shown = !loading && !error ? data : null;

  return (
    <section className="space-y-4">
      <div className="flex flex-wrap items-end justify-between gap-x-4 gap-y-1">
        <div>
          <h2 className="text-[14px] font-semibold text-gray-900">Token usage</h2>
          <p className="text-[11px] text-gray-500">Tokens and cost per provider and model.</p>
        </div>
        {shown ? (
          <div className="text-[11px] text-gray-500 sm:text-right">
            <div>Updated at {fmtUtcHour(shown.refreshed_at)} (hourly refresh)</div>
            {shown.range === '1h' ? (
              <div>showing hour {fmtUtcRange(shown.window.from, shown.window.to)}</div>
            ) : null}
          </div>
        ) : null}
      </div>

      {error ? (
        <div className="rounded-lg bg-red-50 px-4 py-2.5 text-sm text-red-600">{error}</div>
      ) : null}

      {shown ? (
        <>
          <div className="grid grid-cols-2 md:grid-cols-3 lg:grid-cols-6 gap-3">
            <Kpi label="Input" value={fmtCount(shown.totals.input_tokens)} />
            <Kpi label="Output" value={fmtCount(shown.totals.output_tokens)} />
            <Kpi label="Cached" value={fmtCount(shown.totals.cached_tokens)} />
            <Kpi label="Reasoning" value={fmtCount(shown.totals.reasoning_tokens)} />
            <Kpi label="Requests" value={fmtCount(shown.totals.request_count)} />
            <Kpi
              label={`Cost ${money.sourceCurrency(shown.totals)}`}
              value={money.tokenCost(shown.totals)}
            />
          </div>

          {groups.length === 0 ? (
            <div className="rounded-xl border border-gray-200 bg-white p-6 text-center text-[13px] text-gray-500">
              No token usage recorded in this window.
              <div className="mt-1 text-[11px]">
                Totals come from an hourly rollup, so the current hour appears after the next
                refresh.
              </div>
            </div>
          ) : (
            <div className="space-y-4">
              {groups.map((g) => (
                <ProviderTable key={g.provider} provider={g.label} rows={g.rows} />
              ))}
            </div>
          )}
        </>
      ) : !error ? (
        <KpiSkeleton />
      ) : null}
    </section>
  );
}

function KpiSkeleton() {
  return (
    <div className="grid grid-cols-2 md:grid-cols-3 lg:grid-cols-6 gap-3">
      {Array.from({ length: 6 }, (_, i) => (
        <div key={i} className="rounded-xl border border-gray-100 bg-gray-50 p-3">
          <div className="h-2.5 w-12 animate-pulse rounded bg-gray-200" />
          <div className="mt-2 h-5 w-16 animate-pulse rounded bg-gray-200" />
        </div>
      ))}
    </div>
  );
}

function Kpi({ label, value }: { label: string; value: string }) {
  return (
    <div className="rounded-xl border border-gray-200 bg-white p-3">
      <p className="text-[11px] uppercase tracking-wide text-gray-500">{label}</p>
      <p className="mt-1 text-lg font-bold text-gray-900 tabular-nums">{value}</p>
    </div>
  );
}

function ProviderTable({ provider, rows }: { provider: string; rows: ProviderTokenUsageRow[] }) {
  const money = useMoney();
  return (
    <ModelTokenTable
      title={provider}
      rows={rows.map((r) => ({ ...r, cost: money.tokenCost(r) }))}
      formatCount={fmtCount}
    />
  );
}

const FORMAT_FUNCTIONS: Record<string, (v: number) => string> = {
  tokens: (v: number) =>
    v >= 1000 ? `${(v / 1000).toFixed(v % 1000 === 0 ? 0 : 1)}k` : Math.round(v).toLocaleString(),
  ms: (v: number) => (v >= 1000 ? `${(v / 1000).toFixed(v % 1000 === 0 ? 0 : 1)}s` : `${v}ms`),
  tps: (v: number) =>
    v >= 1000 ? `${(v / 1000).toFixed(v % 1000 === 0 ? 0 : 1)}k tok/s` : `${v.toFixed(1)} tok/s`,
};

function formatValue(v: number | null | undefined, kind: string): string {
  if (v == null) return '—';
  const fn = FORMAT_FUNCTIONS[kind] ?? FORMAT_FUNCTIONS.ms;
  return fn(v);
}

function PerformanceMetricsCard({ metric }: { metric: AdminPerformanceMetricsWindow }) {
  const rows: Array<{ title: string; dist: AdminMetricDistribution; kind: string }> = [
    { title: 'Input tokens', dist: metric.prompt_tokens, kind: 'tokens' },
    { title: 'Output tokens', dist: metric.completion_tokens, kind: 'tokens' },
    { title: 'TTFT', dist: metric.ttft_ms, kind: 'ms' },
    { title: 'Throughput', dist: metric.throughput_tps, kind: 'tps' },
  ];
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
        <tbody className="[&>tr+tr>td]:border-t [&>tr+tr>td]:border-gray-100">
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

export function PerformanceMetricsSection({ refreshKey }: { refreshKey?: number }) {
  const {
    data,
    busy: perfMetricsLoading,
    error,
    load: loadPerformanceMetrics,
  } = useRefreshedAdminView(getPerformanceMetrics);
  const perfMetrics = data?.windows ?? [];

  // The server keeps these for a few minutes; an explicit refresh of the page
  // (refreshKey > 0) asks it to recompute, and the section shows the new ones
  // once computed.
  useEffect(() => {
    void loadPerformanceMetrics((refreshKey ?? 0) > 0);
  }, [loadPerformanceMetrics, refreshKey]);

  return (
    <div>
      <div className="mb-2 flex flex-wrap items-end justify-between gap-x-4 gap-y-1">
        <div>
          <h2 className="text-[14px] font-semibold text-gray-900">Performance metrics</h2>
          <p className="text-[11px] text-gray-500">
            Prompt/response length, time-to-first-token, and decode throughput distributions.
          </p>
        </div>
        <div className="flex shrink-0 items-center gap-2 whitespace-nowrap">
          <ComputedAt at={data?.generated_at} refreshing={data?.refreshing} />
          {perfMetricsLoading && (
            <span className="h-4 w-4 animate-spin rounded-full border-2 border-gray-200 border-t-gray-900" />
          )}
        </div>
      </div>
      {error ? (
        <div role="alert" className="mb-3 rounded-lg bg-red-50 px-4 py-2.5 text-sm text-red-600">
          {error}
        </div>
      ) : null}
      {perfMetrics.length > 0 ? (
        <div className="grid gap-3 md:grid-cols-2">
          {perfMetrics.map((metric) => (
            <PerformanceMetricsCard key={metric.key} metric={metric} />
          ))}
        </div>
      ) : !perfMetricsLoading && !error ? (
        <div className="rounded-xl border border-dashed border-gray-200 py-8 text-center">
          <p className="text-[13px] text-gray-500">No performance metrics available.</p>
        </div>
      ) : null}
    </div>
  );
}
