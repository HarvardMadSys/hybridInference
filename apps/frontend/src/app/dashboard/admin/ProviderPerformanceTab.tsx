'use client';

import {
  type MouseEvent as ReactMouseEvent,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from 'react';
import {
  CartesianGrid,
  Line,
  LineChart,
  ReferenceArea,
  ResponsiveContainer,
  Scatter,
  ScatterChart,
  Tooltip,
  XAxis,
  YAxis,
  Legend,
} from 'recharts';
import {
  AdminTtftScatterModel,
  ProviderObservabilityResponse,
  ProviderStatsRow,
  getProviderObservability,
  getProviderStats,
  getTtftScatter,
} from '@/lib/api/admin';
import { ComputedAt } from '@/components/features/admin/ComputedAt';
import { useRefreshedAdminView } from '@/components/features/admin/useRefreshedAdminView';
import { getErrorMessage } from '@/lib/utils/errors';
import { Select } from '@/components/ui/Select';

type RangeKey = '24h' | '7d' | '30d';

const RANGES: { key: RangeKey; label: string; days: number }[] = [
  { key: '24h', label: 'Last 24h', days: 1 },
  { key: '7d', label: 'Last 7d', days: 7 },
  { key: '30d', label: 'Last 30d', days: 30 },
];

function rangeWindow(key: RangeKey): { from: string; to: string } {
  const days = RANGES.find((r) => r.key === key)?.days ?? 7;
  const to = new Date();
  to.setMinutes(0, 0, 0);
  const from = new Date(to.getTime() - days * 24 * 60 * 60 * 1000);
  return { from: from.toISOString(), to: to.toISOString() };
}

function fmtHour(iso: string): string {
  const d = new Date(iso);
  return `${d.getMonth() + 1}/${d.getDate()} ${String(d.getHours()).padStart(2, '0')}:00`;
}

function fmt0(v: unknown): string {
  if (v == null) return '';
  const n = typeof v === 'number' ? v : Number(v);
  return Number.isFinite(n) ? Math.round(n).toLocaleString() : String(v);
}

function pctValue(numerator: number, denominator: number): number | null {
  if (denominator <= 0) return null;
  return (numerator / denominator) * 100;
}

function fmtPctValue(value: number | null, digits = 2): string {
  if (value == null || !Number.isFinite(value)) return '—';
  return `${value.toFixed(digits)}%`;
}

function fmtPct(numerator: number, denominator: number, digits = 2): string {
  return fmtPctValue(pctValue(numerator, denominator), digits);
}

function fmtCompactCount(n: number): string {
  return Math.round(n).toLocaleString();
}

function compactErrorBreakdown(
  rows: ProviderObservabilityResponse['error_types'],
  limit = 6,
): ProviderObservabilityResponse['error_types'] {
  const visible = rows.slice(0, limit);
  if (rows.length <= limit) return visible;

  const remainder = rows.slice(limit).reduce(
    (acc, row) => ({
      count: acc.count + row.count,
      fraction: acc.fraction + row.fraction,
    }),
    { count: 0, fraction: 0 },
  );
  if (remainder.count <= 0) return visible;

  return [...visible, { error_type: 'other', ...remainder }];
}

type AxisDomain = [number, number] | ['auto', 'auto'];
type Scale = 'linear' | 'log';

const Y_AXIS_WIDTH = 48;
const CHART_MARGIN_LEFT = 12;
const CHART_MARGIN_RIGHT = 12;
const CHART_MARGIN_TOP = 8;
const CHART_MARGIN_BOTTOM = 24;
const X_AXIS_HEIGHT = 30;
// The least the throughput axis spans, so providers compare at a glance; faster ones stretch it.
const THROUGHPUT_Y_MAX = 280;
const SCATTER_DOT_RADIUS = 2;

// Label one provider for display. Relabelled routes (the catalog's
// `provider_display_name`) show their name plus the raw label, because that
// label is the key api_logs and every provider view group on.
function providerOptionLabel(provider: string, displayName?: string | null): string {
  return displayName && displayName !== provider ? `${displayName} · ${provider}` : provider;
}

// Recharts derives Scatter symbol size from the ZAxis range, but with no z
// dataKey that path is unreliable across versions and ignored our range. Render
// the marker ourselves so the radius is fixed and explicit.
function ScatterDot(props: { cx?: number; cy?: number; fill?: string; fillOpacity?: number }) {
  const { cx, cy, fill, fillOpacity } = props;
  if (cx == null || cy == null || Number.isNaN(cx) || Number.isNaN(cy)) return null;
  return <circle cx={cx} cy={cy} r={SCATTER_DOT_RADIUS} fill={fill} fillOpacity={fillOpacity} />;
}

// One of each for every draw: Recharts draws all the circles again when it is given another
// element, label or formatter, and a drag to zoom redraws the card with every mouse move.
const SCATTER_DOT = <ScatterDot />;
const SCATTER_TICK = { fontSize: 10, fill: '#6b7280' };
const SCATTER_X_LABEL = {
  value: 'Input length (tokens)',
  position: 'insideBottom',
  offset: -10,
  style: { fontSize: 11, fill: '#6b7280' },
} as const;
const SCATTER_Y_LABEL = {
  value: 'TTFT (ms)',
  angle: -90,
  position: 'insideLeft',
  style: { fontSize: 11, fill: '#6b7280', textAnchor: 'middle' },
} as const;
const formatInputLength = (tokens: number) => Number(tokens).toLocaleString();

function TtftScatterCard({ model }: { model: AdminTtftScatterModel }) {
  const { safePoints, cached, uncached, unknownCache } = useMemo(() => {
    const points = model.points.filter((p) => p.prompt_tokens > 0);
    return {
      safePoints: points,
      cached: points.filter((p) => p.cache_hit === true),
      uncached: points.filter((p) => p.cache_hit === false),
      unknownCache: points.filter((p) => p.cache_hit === null),
    };
  }, [model.points]);
  const heading = `${model.model_id} · ${model.provider}`;

  const [xDomain, setXDomain] = useState<AxisDomain>(['auto', 'auto']);
  const [yDomain, setYDomain] = useState<AxisDomain>(['auto', 'auto']);
  const [xScale, setXScale] = useState<Scale>('log');
  const [yScale, setYScale] = useState<Scale>('linear');
  const [dragStartX, setDragStartX] = useState<number | null>(null);
  const [dragEndX, setDragEndX] = useState<number | null>(null);
  const [dragStartY, setDragStartY] = useState<number | null>(null);
  const [dragEndY, setDragEndY] = useState<number | null>(null);
  const wrapperRef = useRef<HTMLDivElement | null>(null);
  const zoomed = xDomain[0] !== 'auto' || yDomain[0] !== 'auto';

  const dataXMin = useMemo(() => {
    if (safePoints.length === 0) return 1;
    return Math.max(
      1,
      safePoints.reduce((m, p) => Math.min(m, p.prompt_tokens), Infinity),
    );
  }, [safePoints]);
  const dataXMax = useMemo(() => {
    if (safePoints.length === 0) return 10;
    return safePoints.reduce((m, p) => Math.max(m, p.prompt_tokens), 0);
  }, [safePoints]);
  const dataYMin = useMemo(() => {
    if (safePoints.length === 0) return 0;
    return safePoints.reduce((m, p) => Math.min(m, p.ttft_ms), Infinity);
  }, [safePoints]);
  const dataYMax = useMemo(() => {
    if (safePoints.length === 0) return 1;
    return safePoints.reduce((m, p) => Math.max(m, p.ttft_ms), 0);
  }, [safePoints]);

  const visibleXMin = xDomain[0] === 'auto' ? dataXMin : (xDomain[0] as number);
  const visibleXMax = xDomain[1] === 'auto' ? dataXMax : (xDomain[1] as number);

  const xTicks = useMemo(() => {
    const candidates = [
      100, 200, 500, 1000, 2000, 5000, 10000, 20000, 50000, 100000, 200000, 500000, 1000000,
      2000000, 5000000,
    ];
    const visible = candidates.filter((t) => t >= visibleXMin && t <= visibleXMax);
    const MAX_TICKS = 8;
    if (visible.length <= MAX_TICKS) return visible;
    const stride = Math.ceil(visible.length / MAX_TICKS);
    return visible.filter((_, i) => i % stride === 0);
  }, [visibleXMin, visibleXMax]);
  const visibleYMin = yDomain[0] === 'auto' ? dataYMin : (yDomain[0] as number);
  const visibleYMax = yDomain[1] === 'auto' ? dataYMax : (yDomain[1] as number);

  const pixelToX = (clientX: number): number | null => {
    const el = wrapperRef.current;
    if (!el) return null;
    const rect = el.getBoundingClientRect();
    const innerLeft = CHART_MARGIN_LEFT + Y_AXIS_WIDTH;
    const innerRight = rect.width - CHART_MARGIN_RIGHT;
    const innerWidth = innerRight - innerLeft;
    if (innerWidth <= 0) return null;
    const px = clientX - rect.left;
    const frac = Math.min(1, Math.max(0, (px - innerLeft) / innerWidth));
    if (xScale === 'log') {
      const lo = Math.log10(Math.max(visibleXMin, 1));
      const hi = Math.log10(Math.max(visibleXMax, visibleXMin + 1));
      return Math.pow(10, lo + frac * (hi - lo));
    }
    return visibleXMin + frac * (visibleXMax - visibleXMin);
  };

  const pixelToY = (clientY: number): number | null => {
    const el = wrapperRef.current;
    if (!el) return null;
    const rect = el.getBoundingClientRect();
    const innerTop = CHART_MARGIN_TOP;
    const innerBottom = rect.height - CHART_MARGIN_BOTTOM - X_AXIS_HEIGHT;
    const innerHeight = innerBottom - innerTop;
    if (innerHeight <= 0) return null;
    const py = clientY - rect.top;
    const frac = Math.min(1, Math.max(0, (py - innerTop) / innerHeight));
    if (yScale === 'log') {
      const lo = Math.log10(Math.max(visibleYMin, 1));
      const hi = Math.log10(Math.max(visibleYMax, visibleYMin + 1));
      return Math.pow(10, hi - frac * (hi - lo));
    }
    return visibleYMax - frac * (visibleYMax - visibleYMin);
  };

  const onDown = (e: ReactMouseEvent<HTMLDivElement>) => {
    const x = pixelToX(e.clientX);
    const y = pixelToY(e.clientY);
    if (x == null || y == null) return;
    e.preventDefault();
    setDragStartX(x);
    setDragEndX(x);
    setDragStartY(y);
    setDragEndY(y);
  };
  const onMove = (e: ReactMouseEvent<HTMLDivElement>) => {
    if (dragStartX == null) return;
    const x = pixelToX(e.clientX);
    const y = pixelToY(e.clientY);
    if (x == null || y == null) return;
    setDragEndX(x);
    setDragEndY(y);
  };
  const onUp = () => {
    if (dragStartX != null && dragEndX != null) {
      const x1 = Math.min(dragStartX, dragEndX);
      const x2 = Math.max(dragStartX, dragEndX);
      const xMeaningful =
        xScale === 'log'
          ? x2 / Math.max(x1, 1) > 1.05
          : x2 - x1 > Math.max(visibleXMax - visibleXMin, 1) * 0.05;
      if (xMeaningful) {
        setXDomain([xScale === 'log' ? Math.max(x1, 1) : x1, x2]);
      }
    }
    if (dragStartY != null && dragEndY != null) {
      const y1 = Math.min(dragStartY, dragEndY);
      const y2 = Math.max(dragStartY, dragEndY);
      const yMeaningful =
        yScale === 'log'
          ? y2 / Math.max(y1, 1) > 1.05
          : y2 - y1 > Math.max(visibleYMax - visibleYMin, 1) * 0.05;
      if (yMeaningful) {
        setYDomain([yScale === 'log' ? Math.max(y1, 1) : y1, y2]);
      }
    }
    setDragStartX(null);
    setDragEndX(null);
    setDragStartY(null);
    setDragEndY(null);
  };
  const reset = () => {
    setXDomain(['auto', 'auto']);
    setYDomain(['auto', 'auto']);
  };

  const exportCsv = () => {
    const header = 'timestamp,prompt_tokens,ttft_ms,cache_hit\n';
    const body = safePoints
      .map(
        (p) =>
          `${p.timestamp},${p.prompt_tokens},${p.ttft_ms},${p.cache_hit === null ? 'unknown' : p.cache_hit ? 'true' : 'false'}`,
      )
      .join('\n');
    const blob = new Blob([`${header}${body}\n`], { type: 'text/csv;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const safeName = `${model.model_id}_${model.provider}`.replace(/[^A-Za-z0-9._-]+/g, '_');
    const a = document.createElement('a');
    a.href = url;
    a.download = `ttft_${safeName}.csv`;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    URL.revokeObjectURL(url);
  };

  const showDragArea =
    dragStartX != null &&
    dragEndX != null &&
    dragStartY != null &&
    dragEndY != null &&
    (dragStartX !== dragEndX || dragStartY !== dragEndY);

  return (
    <div className="rounded-xl border border-gray-200 bg-white p-4 shadow-sm">
      <div className="flex items-baseline justify-between gap-3">
        <div className="truncate text-[13px] font-semibold text-gray-900" title={heading}>
          {heading}
        </div>
        <div className="flex items-center gap-2">
          {zoomed && (
            <button
              type="button"
              onClick={reset}
              className="inline-flex min-h-8 min-w-8 items-center justify-center rounded border border-gray-200 px-1.5 text-[10px] text-gray-600 hover:bg-gray-50"
            >
              Reset zoom
            </button>
          )}
          <button
            type="button"
            onClick={exportCsv}
            disabled={safePoints.length === 0}
            className="inline-flex min-h-8 min-w-8 items-center justify-center rounded border border-gray-200 px-1.5 text-[10px] text-gray-600 hover:bg-gray-50 disabled:opacity-50 disabled:hover:bg-white"
          >
            Export CSV
          </button>
          <div className="shrink-0 text-[11px] text-gray-500 tabular-nums">
            {safePoints.length.toLocaleString()} {safePoints.length === 1 ? 'pt' : 'pts'}
          </div>
        </div>
      </div>
      <div className="mt-1 flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px] text-gray-600">
        <span className="inline-flex items-center gap-1.5">
          <span className="h-2 w-2 rounded-full bg-emerald-500 opacity-60" aria-hidden="true" />
          Cache hit ({cached.length.toLocaleString()})
        </span>
        <span className="inline-flex items-center gap-1.5">
          <span className="h-2 w-2 rounded-full bg-slate-500 opacity-60" aria-hidden="true" />
          Measured miss ({uncached.length.toLocaleString()})
        </span>
        <span className="inline-flex items-center gap-1.5">
          <span className="h-2 w-2 rounded-full bg-amber-500 opacity-50" aria-hidden="true" />
          Unknown ({unknownCache.length.toLocaleString()})
        </span>
        <span className="text-gray-500">· drag to zoom</span>
        <ScaleToggle label="X" value={xScale} onChange={setXScale} />
        <ScaleToggle label="Y" value={yScale} onChange={setYScale} />
      </div>
      <div
        ref={wrapperRef}
        className="relative mt-3 h-[260px] select-none cursor-crosshair"
        onMouseDown={onDown}
        onMouseMove={onMove}
        onMouseUp={onUp}
        onMouseLeave={() => {
          setDragStartX(null);
          setDragEndX(null);
          setDragStartY(null);
          setDragEndY(null);
        }}
      >
        <ResponsiveContainer width="100%" height="100%">
          <ScatterChart
            margin={{
              top: CHART_MARGIN_TOP,
              right: CHART_MARGIN_RIGHT,
              bottom: CHART_MARGIN_BOTTOM,
              left: CHART_MARGIN_LEFT,
            }}
          >
            <CartesianGrid stroke="#f1f5f9" strokeDasharray="3 3" />
            <XAxis
              type="number"
              dataKey="prompt_tokens"
              name="Input length"
              scale={xScale}
              domain={xDomain}
              allowDataOverflow
              height={X_AXIS_HEIGHT}
              ticks={xScale === 'log' && xTicks.length > 0 ? xTicks : undefined}
              tickFormatter={formatInputLength}
              tick={SCATTER_TICK}
              label={SCATTER_X_LABEL}
            />
            <YAxis
              type="number"
              dataKey="ttft_ms"
              name="TTFT"
              width={Y_AXIS_WIDTH}
              scale={yScale}
              domain={yScale === 'log' ? [Math.max(visibleYMin, 1), visibleYMax] : yDomain}
              allowDataOverflow
              tick={SCATTER_TICK}
              label={SCATTER_Y_LABEL}
            />
            <Tooltip
              cursor={{ strokeDasharray: '3 3' }}
              contentStyle={{ fontSize: 11 }}
              labelFormatter={() => ''}
              formatter={(v) => fmt0(v)}
              wrapperStyle={{ outline: 'none' }}
            />
            <Scatter
              name="Cache hit"
              data={cached}
              fill="#10b981"
              fillOpacity={0.6}
              shape={SCATTER_DOT}
            />
            <Scatter
              name="Measured miss"
              data={uncached}
              fill="#64748b"
              fillOpacity={0.6}
              shape={SCATTER_DOT}
            />
            <Scatter
              name="Unknown"
              data={unknownCache}
              fill="#f59e0b"
              fillOpacity={0.5}
              shape={SCATTER_DOT}
            />
            {showDragArea ? (
              <ReferenceArea
                x1={dragStartX as number}
                x2={dragEndX as number}
                y1={dragStartY as number}
                y2={dragEndY as number}
                fill="#3b82f6"
                fillOpacity={0.1}
                stroke="#3b82f6"
                strokeOpacity={0.4}
              />
            ) : null}
          </ScatterChart>
        </ResponsiveContainer>
      </div>
    </div>
  );
}

function ModelPerformanceSection({ modelId, rows }: { modelId: string; rows: ProviderStatsRow[] }) {
  const chartData = useMemo(
    () =>
      rows.map((r) => ({
        t: fmtHour(r.hour_bucket),
        ttft_p50: r.ttft_p50_ms ?? null,
        ttft_p95: r.ttft_p95_ms ?? null,
        thru_avg: r.throughput_avg_tps ?? null,
        thru_p50: r.throughput_p50_tps ?? null,
        thru_p95: r.throughput_p95_tps ?? null,
      })),
    [rows],
  );

  const totals = useMemo(() => {
    const requests = rows.reduce((acc, r) => acc + r.request_count, 0);
    const errors = rows.reduce((acc, r) => acc + r.error_count, 0);
    const completion = rows.reduce((acc, r) => acc + r.total_completion_tokens, 0);
    const prefill = rows.reduce((acc, r) => acc + (r.total_prompt_tokens ?? 0), 0);
    const reasoning = rows.reduce((acc, r) => acc + (r.total_reasoning_tokens ?? 0), 0);
    const decode = Math.max(completion - reasoning, 0);
    const errorRate = requests === 0 ? 0 : errors / requests;
    return { requests, errors, errorRate, prefill, reasoning, decode };
  }, [rows]);

  if (rows.length === 0) return null;

  return (
    <div className="space-y-4">
      <div className="flex items-center gap-2">
        <h3 className="text-lg font-semibold text-gray-900">{modelId}</h3>
      </div>

      <div className="flex flex-wrap items-center gap-x-6 gap-y-1 text-[13px] text-gray-700">
        <Kpi label="Requests" value={totals.requests.toLocaleString()} />
        <Kpi label="Error rate" value={`${(totals.errorRate * 100).toFixed(2)}%`} />
        <Kpi label="Prefill" value={totals.prefill.toLocaleString()} />
        <Kpi label="Reasoning" value={totals.reasoning.toLocaleString()} />
        <Kpi label="Decode" value={totals.decode.toLocaleString()} />
      </div>

      <div
        data-testid="provider-performance-chart-row"
        className="grid grid-cols-1 gap-3 lg:grid-cols-2"
      >
        <div
          data-testid="provider-performance-ttft-card"
          className="rounded-xl border border-gray-200 p-3"
        >
          <p className="mb-1 text-[13px] font-semibold">TTFT (ms)</p>
          <div className="h-48">
            <ResponsiveContainer width="100%" height="100%">
              <LineChart data={chartData}>
                <CartesianGrid strokeDasharray="3 3" />
                <XAxis dataKey="t" minTickGap={32} tick={{ fontSize: 11 }} />
                <YAxis tick={{ fontSize: 11 }} tickFormatter={fmt0} />
                <Tooltip formatter={(v) => fmt0(v)} />
                <Legend wrapperStyle={{ fontSize: 11 }} />
                <Line type="monotone" dataKey="ttft_p50" stroke="#3b82f6" dot={false} name="p50" />
                <Line type="monotone" dataKey="ttft_p95" stroke="#f59e0b" dot={false} name="p95" />
              </LineChart>
            </ResponsiveContainer>
          </div>
        </div>

        <div
          data-testid="provider-performance-throughput-card"
          className="rounded-xl border border-gray-200 p-3"
        >
          <p className="mb-1 text-[13px] font-semibold">Throughput (tokens/sec)</p>
          <div className="h-48">
            <ResponsiveContainer width="100%" height="100%">
              <LineChart data={chartData}>
                <CartesianGrid strokeDasharray="3 3" />
                <XAxis dataKey="t" minTickGap={32} tick={{ fontSize: 11 }} />
                <YAxis
                  tick={{ fontSize: 11 }}
                  tickFormatter={fmt0}
                  domain={[0, (max: number) => Math.max(THROUGHPUT_Y_MAX, max)]}
                />
                <Tooltip formatter={(v) => fmt0(v)} />
                <Legend wrapperStyle={{ fontSize: 11 }} />
                <Line type="monotone" dataKey="thru_avg" stroke="#10b981" dot={false} name="avg" />
                <Line type="monotone" dataKey="thru_p50" stroke="#3b82f6" dot={false} name="p50" />
                <Line type="monotone" dataKey="thru_p95" stroke="#8b5cf6" dot={false} name="p95" />
              </LineChart>
            </ResponsiveContainer>
          </div>
        </div>
      </div>
    </div>
  );
}

function ProviderObservabilitySection({ data }: { data: ProviderObservabilityResponse | null }) {
  if (!data) return null;

  const providerLabel = providerOptionLabel(data.provider, data.provider_display_name);
  const totals = data.totals;
  const errorRate = pctValue(totals.error_count, totals.request_count);
  const cacheHitRate = pctValue(totals.cache_hit_count, totals.cache_eligible_count);
  const cacheTokenShare = pctValue(totals.cache_read_tokens, totals.cache_eligible_input_tokens);
  const trendData = data.buckets.map((bucket) => ({
    t: fmtHour(bucket.start_time),
    error_rate: pctValue(bucket.error_count, bucket.request_count),
    cache_hit_rate: pctValue(bucket.cache_hit_count, bucket.cache_eligible_count),
  }));
  const errorBreakdownRows = compactErrorBreakdown(data.error_types);
  const maxErrorBreakdownCount = Math.max(...errorBreakdownRows.map((row) => row.count), 1);

  return (
    <div className="space-y-6">
      <section className="space-y-3">
        <div>
          <h2 className="text-[14px] font-semibold text-gray-900">Errors</h2>
          <p className="text-[11px] text-gray-500">{providerLabel}</p>
        </div>

        <div className="flex flex-wrap items-center gap-x-6 gap-y-1 rounded-lg border border-gray-200 px-3 py-2 text-[13px]">
          <Kpi label="Error rate" value={fmtPctValue(errorRate)} />
          <Kpi label="Errors" value={fmtCompactCount(totals.error_count)} />
          <Kpi label="Rate limit" value={fmtPct(totals.rate_limited_count, totals.request_count)} />
          <Kpi label="Timeout" value={fmtPct(totals.timeout_count, totals.request_count)} />
          <Kpi label="5xx" value={fmtPct(totals.server_error_count, totals.request_count)} />
        </div>

        <div className="grid grid-cols-1 gap-3 lg:grid-cols-2">
          <div className="rounded-xl border border-gray-200 p-3">
            <p className="mb-1 text-[13px] font-semibold">Error rate</p>
            <div className="h-48">
              <ResponsiveContainer width="100%" height="100%">
                <LineChart data={trendData}>
                  <CartesianGrid strokeDasharray="3 3" />
                  <XAxis dataKey="t" minTickGap={32} tick={{ fontSize: 11 }} />
                  <YAxis
                    tick={{ fontSize: 11 }}
                    tickFormatter={(v) => `${fmt0(v)}%`}
                    domain={[0, 100]}
                    allowDataOverflow
                  />
                  <Tooltip formatter={(v) => `${fmt0(v)}%`} />
                  <Legend wrapperStyle={{ fontSize: 11 }} />
                  <Line
                    type="monotone"
                    dataKey="error_rate"
                    stroke="#dc2626"
                    dot={false}
                    name="error rate"
                  />
                </LineChart>
              </ResponsiveContainer>
            </div>
          </div>

          <div className="rounded-xl border border-gray-200 p-3">
            <p className="mb-2 text-[13px] font-semibold">Error breakdown</p>
            {data.error_types.length === 0 ? (
              <p className="text-[12px] text-gray-500">No errors in this range.</p>
            ) : (
              <div className="space-y-2">
                {errorBreakdownRows.map((row) => (
                  <div
                    key={row.error_type}
                    className="grid grid-cols-[minmax(96px,0.8fr)_minmax(120px,1.4fr)_auto] items-center gap-3 text-[12px]"
                  >
                    <span className="truncate font-mono text-gray-700">{row.error_type}</span>
                    <div className="h-5 overflow-hidden rounded bg-red-50">
                      <div
                        className="h-full rounded bg-red-500"
                        style={{
                          width: `${Math.max(3, (row.count / maxErrorBreakdownCount) * 100)}%`,
                        }}
                      />
                    </div>
                    <span className="text-right tabular-nums text-gray-500">
                      {fmtCompactCount(row.count)} · {(row.fraction * 100).toFixed(1)}%
                    </span>
                  </div>
                ))}
              </div>
            )}
          </div>
        </div>
      </section>

      <section className="space-y-3">
        <div>
          <h2 className="text-[14px] font-semibold text-gray-900">Cache</h2>
        </div>

        <div className="flex flex-wrap items-center gap-x-6 gap-y-1 rounded-lg border border-gray-200 px-3 py-2 text-[13px]">
          <Kpi label="Cache hit" value={fmtPctValue(cacheHitRate)} />
          <Kpi label="Hits" value={fmtCompactCount(totals.cache_hit_count)} />
          <Kpi label="Eligible reqs" value={fmtCompactCount(totals.cache_eligible_count)} />
          <Kpi label="Cached input" value={fmtPctValue(cacheTokenShare)} />
          <Kpi label="Read tokens" value={fmtCompactCount(totals.cache_read_tokens)} />
          <Kpi label="Write tokens" value={fmtCompactCount(totals.cache_write_tokens)} />
        </div>

        <div className="rounded-xl border border-gray-200 p-3">
          <p className="mb-1 text-[13px] font-semibold">Cache hit rate</p>
          <div className="h-48">
            <ResponsiveContainer width="100%" height="100%">
              <LineChart data={trendData}>
                <CartesianGrid strokeDasharray="3 3" />
                <XAxis dataKey="t" minTickGap={32} tick={{ fontSize: 11 }} />
                <YAxis
                  tick={{ fontSize: 11 }}
                  tickFormatter={(v) => `${fmt0(v)}%`}
                  domain={[0, 100]}
                  allowDataOverflow
                />
                <Tooltip formatter={(v) => `${fmt0(v)}%`} />
                <Legend wrapperStyle={{ fontSize: 11 }} />
                <Line
                  type="monotone"
                  dataKey="cache_hit_rate"
                  stroke="#10b981"
                  dot={false}
                  name="cache hit"
                />
              </LineChart>
            </ResponsiveContainer>
          </div>
        </div>
      </section>
    </div>
  );
}

export function ProviderPerformanceTab() {
  const [allProviders, setAllProviders] = useState<string[]>([]);
  const [providerDisplayNames, setProviderDisplayNames] = useState<Record<string, string>>({});
  const [allPairs, setAllPairs] = useState<{ provider: string; model_id: string }[]>([]);
  const [provider, setProvider] = useState<string>('');
  const [model, setModel] = useState<string>('__all__');
  const [range, setRange] = useState<RangeKey>('7d');
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [initializing, setInitializing] = useState(true);
  // Only the selected provider's series: all of them together run to megabytes.
  const fetchTtftScatter = useCallback(() => getTtftScatter({ provider }), [provider]);
  const {
    data: ttftScatterView,
    busy: ttftScatterLoading,
    error: ttftScatterError,
    load: loadTtftScatter,
  } = useRefreshedAdminView(fetchTtftScatter);
  const [modelRows, setModelRows] = useState<Record<string, ProviderStatsRow[]>>({});
  const [observability, setObservability] = useState<ProviderObservabilityResponse | null>(null);

  // The server keeps the scatter for a few minutes; switching provider reads
  // what it keeps.
  useEffect(() => {
    if (!provider) return;
    void loadTtftScatter();
  }, [loadTtftScatter, provider]);

  const providerModels = useMemo(
    () =>
      Array.from(new Set(allPairs.filter((p) => p.provider === provider).map((p) => p.model_id))),
    [allPairs, provider],
  );

  // Client-side filter for the model performance sections. `__all__` keeps
  // every model of the provider; the full model set is already loaded.
  const visibleModelIds = useMemo(
    () => (model === '__all__' ? providerModels : providerModels.filter((m) => m === model)),
    [providerModels, model],
  );

  // Only the latest read of each may land: after a switch, a slower answer for
  // the earlier selection is dropped.
  const dataGeneration = useRef(0);
  const observabilityGeneration = useRef(0);

  const loadData = useCallback(async (prov: string, rangeKey: RangeKey) => {
    if (!prov) return;
    const mine = ++dataGeneration.current;
    setLoading(true);
    setError(null);
    setModelRows({});
    try {
      const window_ = rangeWindow(rangeKey);
      const resp = await getProviderStats({
        provider: prov,
        model_id: '__all__',
        from: window_.from,
        to: window_.to,
      });
      if (mine !== dataGeneration.current) return;
      setAllProviders(resp.providers);
      setProviderDisplayNames(resp.provider_display_names ?? {});
      setAllPairs(resp.pairs);
      const grouped: Record<string, ProviderStatsRow[]> = {};
      for (const row of resp.rows) {
        const key = row.model_id;
        (grouped[key] ??= []).push(row);
      }
      setModelRows(grouped);
    } catch (exc) {
      if (mine === dataGeneration.current) setError(getErrorMessage(exc));
    } finally {
      if (mine === dataGeneration.current) setLoading(false);
    }
  }, []);

  const loadObservability = useCallback(
    async (prov: string, rangeKey: RangeKey, modelKey: string) => {
      if (!prov) return;
      const mine = ++observabilityGeneration.current;
      setObservability(null);
      try {
        const window_ = rangeWindow(rangeKey);
        const resp = await getProviderObservability({
          provider: prov,
          model_id: modelKey,
          from: window_.from,
          to: window_.to,
        });
        if (mine === observabilityGeneration.current) setObservability(resp);
      } catch {
        if (mine === observabilityGeneration.current) setObservability(null);
      }
    },
    [],
  );

  const initializedRef = useRef(false);
  useEffect(() => {
    if (initializedRef.current) return;
    let cancelled = false;
    (async () => {
      try {
        const window_ = rangeWindow(range);
        const resp = await getProviderStats({
          provider: '__none__',
          model_id: '__none__',
          from: window_.from,
          to: window_.to,
        });
        if (cancelled) return;
        setAllProviders(resp.providers);
        setProviderDisplayNames(resp.provider_display_names ?? {});
        setAllPairs(resp.pairs);
        // Prefer a provider that actually has data in the selected window so
        // the tab doesn't open empty; fall back to the full list otherwise.
        const candidates =
          resp.window_providers.length > 0 ? resp.window_providers : resp.providers;
        if (candidates.length > 0) {
          setProvider(candidates[0]);
        }
      } catch (exc) {
        if (!cancelled) setError(getErrorMessage(exc));
      } finally {
        if (!cancelled) {
          initializedRef.current = true;
          setInitializing(false);
        }
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [range]);

  useEffect(() => {
    if (initializing) return;
    if (!provider) return;
    void loadData(provider, range);
  }, [provider, range, loadData, initializing]);

  useEffect(() => {
    if (initializing) return;
    if (!provider) return;
    void loadObservability(provider, range, model);
  }, [provider, range, model, loadObservability, initializing]);

  // Until the switched-to provider's answer arrives, the view still holds the
  // previous provider's series.
  const scatterForProvider = useMemo(
    () => (ttftScatterView?.models ?? []).filter((m) => m.provider === provider),
    [ttftScatterView, provider],
  );
  const visibleScatter = useMemo(
    () =>
      model === '__all__'
        ? scatterForProvider
        : scatterForProvider.filter((m) => m.model_id === model),
    [scatterForProvider, model],
  );

  const overallTotals = useMemo(() => {
    const allRows = visibleModelIds.flatMap((m) => modelRows[m] ?? []);
    const requests = allRows.reduce((acc, r) => acc + r.request_count, 0);
    const errors = allRows.reduce((acc, r) => acc + r.error_count, 0);
    const completion = allRows.reduce((acc, r) => acc + r.total_completion_tokens, 0);
    const prefill = allRows.reduce((acc, r) => acc + (r.total_prompt_tokens ?? 0), 0);
    const reasoning = allRows.reduce((acc, r) => acc + (r.total_reasoning_tokens ?? 0), 0);
    const decode = Math.max(completion - reasoning, 0);
    const errorRate = requests === 0 ? 0 : errors / requests;
    return { requests, errors, errorRate, prefill, reasoning, decode };
  }, [visibleModelIds, modelRows]);

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap gap-3 items-end">
        <label className="w-full text-sm sm:w-auto">
          <span className="block text-gray-500 mb-1">Provider</span>
          <Select
            value={provider}
            onValueChange={(next) => {
              setProvider(next);
              // Model lists differ per provider; clear the filter on switch.
              setModel('__all__');
            }}
            options={allProviders.map((p) => ({
              value: p,
              label: providerOptionLabel(p, providerDisplayNames[p]),
            }))}
            placeholder={
              allProviders.length === 0 ? 'No providers with performance data' : 'Choose a provider'
            }
            aria-label="Provider"
            title={providerOptionLabel(provider, providerDisplayNames[provider])}
            className="w-full sm:w-56"
          />
        </label>
        <label className="w-full text-sm sm:w-auto">
          <span className="block text-gray-500 mb-1">Model</span>
          <Select
            value={model}
            onValueChange={setModel}
            options={[
              { value: '__all__', label: 'All models' },
              ...providerModels.map((m) => ({ value: m, label: m })),
            ]}
            aria-label="Model"
            searchPlaceholder="Search models…"
            className="w-full sm:w-56"
          />
        </label>
        <label className="w-full text-sm sm:w-auto">
          <span className="block text-gray-500 mb-1">Range</span>
          <Select<RangeKey>
            value={range}
            onValueChange={setRange}
            options={RANGES.map((r) => ({ value: r.key, label: r.label }))}
            aria-label="Range"
            className="w-full sm:w-40"
          />
        </label>
      </div>

      {error ? <div className="text-red-600 text-sm">{error}</div> : null}
      {loading || initializing ? <div className="text-gray-500 text-sm">Loading…</div> : null}

      {!initializing && !loading && (
        <div className="flex flex-wrap items-center gap-x-6 gap-y-1 rounded-lg border border-gray-200 px-3 py-2 text-[13px]">
          <Kpi label="Total requests" value={overallTotals.requests.toLocaleString()} />
          <Kpi label="Error rate" value={`${(overallTotals.errorRate * 100).toFixed(2)}%`} />
          <Kpi label="Prefill" value={overallTotals.prefill.toLocaleString()} />
          <Kpi label="Reasoning" value={overallTotals.reasoning.toLocaleString()} />
          <Kpi label="Decode" value={overallTotals.decode.toLocaleString()} />
        </div>
      )}

      <ProviderObservabilitySection data={observability} />

      {visibleModelIds.map((modelId) => (
        <ModelPerformanceSection key={modelId} modelId={modelId} rows={modelRows[modelId] ?? []} />
      ))}

      <div>
        <div className="mb-3 flex flex-wrap items-start justify-between gap-x-4 gap-y-2">
          <div>
            <h2 className="text-[14px] font-semibold text-gray-900">
              TTFT vs input length (last 1000 per model and cache class)
            </h2>
            <p className="text-[12px] text-gray-500">
              Per-model scatter of time-to-first-token against prompt length, split by prompt-cache
              hit.
            </p>
          </div>
          <div className="flex shrink-0 items-center gap-2">
            <ComputedAt
              at={ttftScatterView?.generated_at}
              refreshing={ttftScatterView?.refreshing}
            />
            {ttftScatterLoading && (
              <span className="h-4 w-4 shrink-0 animate-spin rounded-full border-2 border-gray-200 border-t-gray-900" />
            )}
          </div>
        </div>
        {ttftScatterError && (
          <div className="mb-3 rounded-xl border border-red-200 bg-red-50 px-4 py-3">
            <p className="text-[13px] text-red-700">
              Failed to load scatter data: {ttftScatterError}
            </p>
          </div>
        )}
        {visibleScatter.length > 0 ? (
          <div className="grid gap-3 lg:grid-cols-2">
            {visibleScatter.map((m) => (
              <TtftScatterCard key={`${m.model_id}::${m.provider}`} model={m} />
            ))}
          </div>
        ) : !ttftScatterLoading && !ttftScatterError ? (
          <div className="rounded-xl border border-dashed border-gray-200 py-8 text-center">
            <p className="text-[13px] text-gray-500">No scatter data available.</p>
          </div>
        ) : null}
      </div>
    </div>
  );
}

function ScaleToggle({
  label,
  value,
  onChange,
}: {
  label: string;
  value: Scale;
  onChange: (s: Scale) => void;
}) {
  return (
    <span className="inline-flex items-center gap-1">
      <span className="text-gray-500">{label}:</span>
      <span className="inline-flex overflow-hidden rounded border border-gray-200">
        {(['linear', 'log'] as Scale[]).map((s) => (
          <button
            key={s}
            type="button"
            onClick={() => onChange(s)}
            className={
              value === s
                ? 'inline-flex min-h-8 min-w-8 items-center justify-center bg-gray-900 px-1.5 text-[10px] text-white'
                : 'inline-flex min-h-8 min-w-8 items-center justify-center px-1.5 text-[10px] text-gray-600 hover:bg-gray-50'
            }
          >
            {s}
          </button>
        ))}
      </span>
    </span>
  );
}

function Kpi({ label, value }: { label: string; value: string }) {
  return (
    <div className="inline-flex items-baseline gap-1.5">
      <span className="text-[11px] uppercase tracking-wide text-gray-500">{label}</span>
      <span className="text-sm font-semibold tabular-nums text-gray-900">{value}</span>
    </div>
  );
}
