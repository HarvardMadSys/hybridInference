'use client';

import { useCallback, useEffect, useRef, useState, type ReactNode } from 'react';
import {
  Bar,
  CartesianGrid,
  ComposedChart,
  Legend,
  Line,
  LineChart,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from 'recharts';

import {
  getTrafficMirrorSummary,
  type TrafficMirrorBreakdownRow,
  type TrafficMirrorBucket,
  type TrafficMirrorSummary,
  type TrafficMirrorSummaryHours,
} from '@/lib/api/admin';
import { APIError, getErrorMessage } from '@/lib/utils/errors';

import { AdminEmptyState, AdminLoading, AdminNotice } from './AdminPrimitives';
import { BUTTON_SECONDARY, NOTICE_ACTION, PANEL, TABLE_CELL, TABLE_HEAD_CELL } from './adminStyles';
import { ComputedAt } from './ComputedAt';
import { bucketLabel } from './EndpointTrendCharts';
import {
  COPY_STATUS_LABELS,
  DECLINE_REASON_LABELS,
  METRIC_TEXT,
  formatCount,
  formatInterval,
  formatMs,
  formatPercent,
  formatPoints,
  formatSigned,
  formatUsd,
  labelOf,
} from './trafficMirrorText';

// Two series per line chart, told apart by the legend and the tooltip as well
// as by color; the same blue and amber as the Recent Requests trend charts.
const PRIMARY_COLOR = '#3b82f6';
const MIRROR_COLOR = '#d97706';
// The copy's line is dashed; its dots are drawn whole, or they inherit the dashes.
const SOLID_DOT = { r: 2.5, strokeDasharray: 'none' };
// The samples chart: each color clears 3:1 against a white surface.
const OUTCOME_COLORS = {
  mirror_ok: '#059669',
  mirror_failed: '#d97706',
  mirror_other: '#7c3aed',
  declined: '#6b7280',
  primary_failed: '#dc2626',
} as const;
// The samples chart's legend follows the bars, then the line, not the alphabet.
const SAMPLE_SERIES = ['mirror_ok', 'mirror_failed', 'mirror_other', 'declined', 'primary_failed'];
/** Past this many buckets, the charts draw the summary's buckets as they came. */
const MAX_CHART_BUCKETS = 400;

const BREAKDOWNS: ReadonlyArray<{ key: string; label: string }> = [
  { key: 'stream', label: 'Stream mode' },
  { key: 'primary_endpoint', label: "User's endpoint" },
  { key: 'mirror_endpoint', label: "Copy's endpoint" },
];

function Tile({ label, value, hint }: { label: string; value: string; hint?: string }) {
  return (
    <div className={`${PANEL} px-3 py-2.5`} title={hint}>
      <p className="text-[11px] font-medium uppercase tracking-wide text-gray-500">{label}</p>
      <p className="mt-0.5 text-[18px] font-semibold tabular-nums text-gray-900">{value}</p>
    </div>
  );
}

function Card({ title, children }: { title: string; children: ReactNode }) {
  return (
    <div className={`${PANEL} p-4`}>
      <h4 className="mb-2 text-[12px] font-semibold text-gray-900">{title}</h4>
      {children}
    </div>
  );
}

function OutcomeTable({ summary }: { summary: TrafficMirrorSummary }) {
  const { outcomes } = summary;
  const cell = 'px-3 py-2 text-right text-[13px] tabular-nums text-gray-900';
  return (
    <Card title="Outcomes">
      <table className="w-full" aria-label="Outcomes of both arms">
        <thead>
          <tr>
            <th className="px-3 py-1" />
            <th className="px-3 py-1 text-right text-[11px] font-medium text-gray-500">
              Copy succeeded
            </th>
            <th className="px-3 py-1 text-right text-[11px] font-medium text-gray-500">
              Copy failed
            </th>
          </tr>
        </thead>
        <tbody className="divide-y divide-gray-100">
          <tr>
            <th scope="row" className="px-3 py-2 text-left text-[12px] font-medium text-gray-700">
              User&apos;s request succeeded
            </th>
            <td className={cell}>{formatCount(outcomes.both_ok)}</td>
            <td className={cell}>{formatCount(outcomes.primary_ok_mirror_failed)}</td>
          </tr>
          <tr>
            <th scope="row" className="px-3 py-2 text-left text-[12px] font-medium text-gray-700">
              User&apos;s request failed
            </th>
            <td className={cell}>{formatCount(outcomes.primary_failed_mirror_ok)}</td>
            <td className={cell}>{formatCount(outcomes.both_failed)}</td>
          </tr>
        </tbody>
      </table>
      <p className="mt-2 text-[11px] text-gray-500">
        {formatCount(outcomes.aborted)} aborted: the user disconnected, or the copy was cancelled,
        found no free slot or was not sent. Aborted samples are left out of the success rates.
      </p>
    </Card>
  );
}

function SuccessCard({ summary }: { summary: TrafficMirrorSummary }) {
  const { success, answers, cost } = summary;
  return (
    <Card title="Success, answers and cost">
      <dl className="grid grid-cols-[auto,1fr] gap-x-4 gap-y-1.5 text-[12px]">
        <dt className="text-gray-500">User&apos;s request succeeded</dt>
        <dd className="tabular-nums text-gray-900">{formatPercent(success.primary_rate)}</dd>
        <dt className="text-gray-500">Copy succeeded</dt>
        <dd className="tabular-nums text-gray-900">{formatPercent(success.mirror_rate)}</dd>
        <dt className="text-gray-500">Difference (copy − user)</dt>
        <dd className="tabular-nums text-gray-900">
          {formatPoints(success.delta)}
          {success.ci95_low !== null && success.ci95_high !== null ? (
            <span className="text-gray-500">
              {' '}
              (95% CI {formatPoints(success.ci95_low)} to {formatPoints(success.ci95_high)})
            </span>
          ) : null}
          <span className="text-gray-500"> over {formatCount(success.n)} samples</span>
        </dd>
        <dt className="text-gray-500">Same answer</dt>
        <dd className="tabular-nums text-gray-900">
          {formatCount(answers.identical)} of {formatCount(answers.compared)}
          {answers.compared > 0 ? (
            <span className="text-gray-500">
              {' '}
              ({formatPercent(answers.identical / answers.compared)})
            </span>
          ) : null}
        </dd>
        <dt className="text-gray-500">Finish reasons differ</dt>
        <dd className="tabular-nums text-gray-900">{formatCount(answers.finish_reasons_differ)}</dd>
        <dt className="text-gray-500">Copies&apos; cost</dt>
        <dd className="tabular-nums text-gray-900">
          {formatUsd(cost.mirror_usd)}{' '}
          <span className="text-gray-500">
            at the target&apos;s price, never charged; users&apos; requests{' '}
            {formatUsd(cost.primary_usd)}
          </span>
        </dd>
      </dl>
    </Card>
  );
}

function MetricsTable({ summary }: { summary: TrafficMirrorSummary }) {
  return (
    <div className={`${PANEL} overflow-x-auto`}>
      <table className="min-w-full divide-y divide-gray-100" aria-label="Measurements by arm">
        <thead>
          <tr>
            <th className={TABLE_HEAD_CELL}>Over samples both answered</th>
            <th className={`${TABLE_HEAD_CELL} text-right`}>User p50</th>
            <th className={`${TABLE_HEAD_CELL} text-right`}>Copy p50</th>
            <th className={`${TABLE_HEAD_CELL} text-right`}>User p90 / p99</th>
            <th className={`${TABLE_HEAD_CELL} text-right`}>Copy p90 / p99</th>
            <th className={`${TABLE_HEAD_CELL} text-right`}>Mean difference</th>
            <th className={`${TABLE_HEAD_CELL} text-right`}>95% CI</th>
            <th className={`${TABLE_HEAD_CELL} text-right`}>Pairs</th>
          </tr>
        </thead>
        <tbody className="divide-y divide-gray-100">
          {METRIC_TEXT.map(({ key, label, format }) => {
            const metric = summary.metrics[key];
            if (!metric) return null;
            return (
              <tr key={key}>
                <th scope="row" className={`${TABLE_CELL} text-left font-medium text-gray-900`}>
                  {label}
                </th>
                <td className={`${TABLE_CELL} text-right tabular-nums`}>
                  {format(metric.primary.p50)}
                </td>
                <td className={`${TABLE_CELL} text-right tabular-nums`}>
                  {format(metric.mirror.p50)}
                </td>
                <td className={`${TABLE_CELL} text-right tabular-nums text-gray-500`}>
                  {format(metric.primary.p90)} / {format(metric.primary.p99)}
                </td>
                <td className={`${TABLE_CELL} text-right tabular-nums text-gray-500`}>
                  {format(metric.mirror.p90)} / {format(metric.mirror.p99)}
                </td>
                <td className={`${TABLE_CELL} text-right tabular-nums font-medium text-gray-900`}>
                  {formatSigned(metric.delta.mean, format)}
                </td>
                <td className={`${TABLE_CELL} text-right tabular-nums text-gray-500`}>
                  {formatInterval(metric.delta.ci95_low, metric.delta.ci95_high, format)}
                </td>
                <td className={`${TABLE_CELL} text-right tabular-nums text-gray-500`}>
                  {formatCount(metric.delta.n)}
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

function CountList({
  title,
  rows,
  empty,
}: {
  title: string;
  rows: Array<{ label: string; count: number; key: string }>;
  empty: string;
}) {
  return (
    <Card title={title}>
      {rows.length === 0 ? (
        <p className="text-[12px] text-gray-500">{empty}</p>
      ) : (
        <ul className="divide-y divide-gray-100">
          {rows.map((row) => (
            <li
              key={row.key}
              className="flex items-center justify-between gap-3 py-1.5 text-[12px]"
            >
              <span className="text-gray-700">{row.label}</span>
              <span className="tabular-nums text-gray-900">{formatCount(row.count)}</span>
            </li>
          ))}
        </ul>
      )}
    </Card>
  );
}

function BreakdownTable({ rows, label }: { rows: TrafficMirrorBreakdownRow[]; label: string }) {
  if (rows.length === 0) {
    return <AdminEmptyState title="Nothing to break down in this window." />;
  }
  return (
    <div className={`${PANEL} overflow-x-auto`}>
      <table className="min-w-full divide-y divide-gray-100" aria-label={`Samples by ${label}`}>
        <thead>
          <tr>
            <th className={TABLE_HEAD_CELL}>{label}</th>
            <th className={`${TABLE_HEAD_CELL} text-right`}>Samples</th>
            <th className={`${TABLE_HEAD_CELL} text-right`}>Both OK</th>
            <th className={`${TABLE_HEAD_CELL} text-right`}>User failed</th>
            <th className={`${TABLE_HEAD_CELL} text-right`}>Copy failed</th>
            <th className={`${TABLE_HEAD_CELL} text-right`}>Declined</th>
            <th className={`${TABLE_HEAD_CELL} text-right`}>Latency difference</th>
            <th className={`${TABLE_HEAD_CELL} text-right`}>TTFT difference</th>
          </tr>
        </thead>
        <tbody className="divide-y divide-gray-100">
          {rows.map((row) => (
            <tr key={row.key ?? '\u0000none'}>
              <td className={`${TABLE_CELL} font-mono text-[12px]`}>{row.key ?? '—'}</td>
              <td className={`${TABLE_CELL} text-right tabular-nums`}>
                {formatCount(row.samples)}
              </td>
              <td className={`${TABLE_CELL} text-right tabular-nums`}>
                {formatCount(row.both_ok)}
              </td>
              <td className={`${TABLE_CELL} text-right tabular-nums`}>
                {formatCount(row.primary_failed)}
              </td>
              <td className={`${TABLE_CELL} text-right tabular-nums`}>
                {formatCount(row.mirror_failed)}
              </td>
              <td className={`${TABLE_CELL} text-right tabular-nums`}>
                {formatCount(row.declined)}
              </td>
              <td className={`${TABLE_CELL} text-right tabular-nums`}>
                {formatSigned(row.latency_delta_ms, formatMs)}
              </td>
              <td className={`${TABLE_CELL} text-right tabular-nums`}>
                {formatSigned(row.ttft_delta_ms, formatMs)}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function emptyBucket(start: string): TrafficMirrorBucket {
  return {
    start,
    samples: 0,
    declined: 0,
    mirror_ok: 0,
    mirror_failed: 0,
    primary_failed: 0,
    both_ok: 0,
    primary_latency_p50: null,
    mirror_latency_p50: null,
    primary_ttft_p50: null,
    mirror_ttft_p50: null,
  };
}

/**
 * Every bucket of the window, oldest first, the quiet ones included.
 *
 * The summary returns only the buckets that hold samples, and the charts' x
 * axis is a list of buckets, so two buckets a day apart would otherwise be
 * drawn side by side. Buckets start on whole multiples of their width since
 * the epoch, as the summary counts them; a summary whose buckets do not is
 * drawn as it came.
 */
export function chartBuckets(
  summary: Pick<TrafficMirrorSummary, 'since' | 'until' | 'bucket_seconds' | 'buckets'>,
): TrafficMirrorBucket[] {
  const width = summary.bucket_seconds * 1000;
  const since = Date.parse(summary.since);
  const until = Date.parse(summary.until);
  if (!(width > 0) || Number.isNaN(since) || Number.isNaN(until)) return summary.buckets;
  let first = Math.floor(since / width) * width;
  // A window that ends on a bucket's first instant holds nothing of that bucket.
  let last = Math.floor(Math.max(until - 1, since) / width) * width;
  const byStart = new Map<number, TrafficMirrorBucket>();
  for (const bucket of summary.buckets) {
    const start = Date.parse(bucket.start);
    if (Number.isNaN(start) || start % width !== 0) return summary.buckets;
    byStart.set(start, bucket);
    first = Math.min(first, start);
    last = Math.max(last, start);
  }
  if ((last - first) / width >= MAX_CHART_BUCKETS) return summary.buckets;
  const filled: TrafficMirrorBucket[] = [];
  for (let start = first; start <= last; start += width) {
    filled.push(byStart.get(start) ?? emptyBucket(new Date(start).toISOString()));
  }
  return filled;
}

/**
 * The charts' rows, one per bucket.
 *
 * The bars split each bucket's samples by what became of the copy — it
 * succeeded, failed, was aborted or left no result, or was declined — so they
 * add up to the samples. The user's failures are counted whatever the copy
 * did, so they are a line over the bars, not a share of them; a bucket
 * without samples has no point on it.
 */
export function trendPoints(summary: TrafficMirrorSummary) {
  const bucketMinutes = Math.round(summary.bucket_seconds / 60);
  const days = summary.hours / 24;
  return chartBuckets(summary).map((bucket) => ({
    label: bucketLabel(bucket.start, bucketMinutes, days),
    // The axis may give a clock time alone, and a day's window can hold the
    // same clock time twice, so the tooltip names the day as well.
    when: bucketLabel(bucket.start, bucketMinutes, Number.POSITIVE_INFINITY),
    primary_latency: bucket.primary_latency_p50,
    mirror_latency: bucket.mirror_latency_p50,
    primary_ttft: bucket.primary_ttft_p50,
    mirror_ttft: bucket.mirror_ttft_p50,
    mirror_ok: bucket.mirror_ok,
    mirror_failed: bucket.mirror_failed,
    mirror_other: Math.max(
      0,
      bucket.samples - bucket.declined - bucket.mirror_ok - bucket.mirror_failed,
    ),
    declined: bucket.declined,
    primary_failed: bucket.samples > 0 ? bucket.primary_failed : null,
  }));
}

function TrendCharts({ summary }: { summary: TrafficMirrorSummary }) {
  if (summary.buckets.length === 0) return null;
  const points = trendPoints(summary);
  const msTooltip = (value: unknown) =>
    typeof value === 'number' ? formatMs(value) : String(value ?? '—');
  const whenLabel = (label: unknown, payload: ReadonlyArray<{ payload?: { when?: string } }>) =>
    payload?.[0]?.payload?.when ?? String(label);
  const lineChart = (title: string, primaryKey: string, mirrorKey: string) => (
    <figure className={`${PANEL} p-3`}>
      <figcaption className="mb-1 text-[12px] font-semibold text-gray-900">{title}</figcaption>
      <div className="h-48">
        <ResponsiveContainer width="100%" height="100%">
          <LineChart data={points} margin={{ top: 4, right: 8, bottom: 0, left: 0 }}>
            <CartesianGrid stroke="#f1f5f9" strokeDasharray="3 3" />
            <XAxis dataKey="label" minTickGap={28} tick={{ fontSize: 10 }} stroke="#94a3b8" />
            <YAxis tick={{ fontSize: 10 }} stroke="#94a3b8" width={52} />
            <Tooltip
              formatter={msTooltip}
              labelFormatter={whenLabel}
              contentStyle={{ fontSize: 11 }}
            />
            <Legend wrapperStyle={{ fontSize: 11 }} />
            {/* No connectNulls: a bucket without both answers is a gap, not a slope. */}
            <Line
              type="monotone"
              dataKey={primaryKey}
              name="User's request"
              stroke={PRIMARY_COLOR}
              strokeWidth={2}
              dot={{ r: 2.5 }}
            />
            <Line
              type="monotone"
              dataKey={mirrorKey}
              name="Copy"
              stroke={MIRROR_COLOR}
              strokeWidth={2}
              strokeDasharray="5 3"
              dot={SOLID_DOT}
              activeDot={{ r: 4, strokeDasharray: 'none' }}
            />
          </LineChart>
        </ResponsiveContainer>
      </div>
    </figure>
  );
  return (
    <div className="grid gap-3 lg:grid-cols-3">
      {lineChart('Median latency', 'primary_latency', 'mirror_latency')}
      {lineChart('Median time to first token', 'primary_ttft', 'mirror_ttft')}
      <figure className={`${PANEL} p-3`}>
        <figcaption className="mb-1 text-[12px] font-semibold text-gray-900">Samples</figcaption>
        <div className="h-48">
          <ResponsiveContainer width="100%" height="100%">
            <ComposedChart data={points} margin={{ top: 4, right: 8, bottom: 0, left: 0 }}>
              <CartesianGrid stroke="#f1f5f9" strokeDasharray="3 3" />
              <XAxis dataKey="label" minTickGap={28} tick={{ fontSize: 10 }} stroke="#94a3b8" />
              <YAxis tick={{ fontSize: 10 }} stroke="#94a3b8" width={40} allowDecimals={false} />
              <Tooltip labelFormatter={whenLabel} contentStyle={{ fontSize: 11 }} />
              <Legend
                wrapperStyle={{ fontSize: 11 }}
                itemSorter={(item) => SAMPLE_SERIES.indexOf(String(item.dataKey))}
              />
              <Bar dataKey="mirror_ok" name="Copy OK" stackId="s" fill={OUTCOME_COLORS.mirror_ok} />
              <Bar
                dataKey="mirror_failed"
                name="Copy failed"
                stackId="s"
                fill={OUTCOME_COLORS.mirror_failed}
              />
              <Bar
                dataKey="mirror_other"
                name="Copy aborted or no result"
                stackId="s"
                fill={OUTCOME_COLORS.mirror_other}
              />
              <Bar dataKey="declined" name="Declined" stackId="s" fill={OUTCOME_COLORS.declined} />
              <Line
                type="monotone"
                dataKey="primary_failed"
                name="User's request failed"
                stroke={OUTCOME_COLORS.primary_failed}
                strokeWidth={2}
                dot={{ r: 2.5 }}
              />
            </ComposedChart>
          </ResponsiveContainer>
        </div>
      </figure>
    </div>
  );
}

/**
 * One test's comparison over a window: what was sampled and copied, the 2×2
 * table of outcomes, the success rates and each measurement arm against arm
 * with the paired difference and its 95% confidence interval, the declines,
 * the copies' statuses, breakdowns and a time series.
 *
 * The gateway reuses a summary for 20 seconds; Refresh asks for a new one.
 */
export function TrafficMirrorSummaryPanel({
  testId,
  hours,
}: {
  testId: string;
  hours: TrafficMirrorSummaryHours;
}) {
  const [summary, setSummary] = useState<TrafficMirrorSummary | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [breakdown, setBreakdown] = useState(BREAKDOWNS[0].key);
  // A slow answer for an earlier window or test never replaces a newer one.
  const seq = useRef(0);

  const load = useCallback(
    async (refresh: boolean) => {
      const current = ++seq.current;
      setLoading(true);
      try {
        const next = await getTrafficMirrorSummary(testId, { hours, refresh });
        if (current !== seq.current) return;
        setSummary(next);
        setError(null);
      } catch (err) {
        if (current !== seq.current) return;
        setError(err instanceof APIError && err.message ? err.message : getErrorMessage(err));
      } finally {
        if (current === seq.current) setLoading(false);
      }
    },
    [testId, hours],
  );

  useEffect(() => {
    setSummary((current) => (current && current.test_id === testId ? current : null));
    void load(false);
  }, [load, testId]);

  const shownSummary =
    summary && summary.test_id === testId && summary.hours === hours ? summary : null;
  const declines = (shownSummary?.declines ?? []).map((row) => ({
    key: row.reason ?? '\u0000none',
    label: labelOf(DECLINE_REASON_LABELS, row.reason),
    count: row.count,
  }));
  const statuses = (shownSummary?.mirror_statuses ?? []).map((row) => ({
    key: `${row.status ?? ''}\u0000${row.error_class ?? ''}`,
    label:
      labelOf(COPY_STATUS_LABELS, row.status) + (row.error_class ? ` · ${row.error_class}` : ''),
    count: row.count,
  }));
  const breakdownLabel = BREAKDOWNS.find((option) => option.key === breakdown)?.label ?? breakdown;

  return (
    <section aria-label="Comparison" className="space-y-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h3 className="text-[13px] font-semibold text-gray-900">Comparison</h3>
        <div className="flex items-center gap-3">
          <ComputedAt at={shownSummary?.generated_at} refreshing={loading} />
          <button
            type="button"
            className={BUTTON_SECONDARY}
            disabled={loading}
            onClick={() => void load(true)}
          >
            Refresh
          </button>
        </div>
      </div>
      {error ? (
        <AdminNotice
          role="alert"
          action={
            <button type="button" className={NOTICE_ACTION} onClick={() => void load(false)}>
              Retry
            </button>
          }
        >
          Could not load the comparison: {error}
        </AdminNotice>
      ) : null}
      {!shownSummary ? (
        loading ? (
          <AdminLoading size="sm" label="Comparing…" />
        ) : null
      ) : shownSummary.counts.sampled === 0 ? (
        <AdminEmptyState title="No samples in this window yet.">
          A sample is written once both the user&apos;s request and its copy have ended.
        </AdminEmptyState>
      ) : (
        <div className="space-y-4">
          <div className="grid grid-cols-2 gap-3 sm:grid-cols-5">
            <Tile
              label="Samples"
              value={formatCount(shownSummary.counts.sampled)}
              hint="Requests this test sampled in the window"
            />
            <Tile
              label="Copied"
              value={formatCount(shownSummary.counts.mirrored)}
              hint="Samples whose copy was sent and ended"
            />
            <Tile
              label="Declined"
              value={formatCount(shownSummary.counts.declined)}
              hint="Samples not copied: a cap was full, the target was backing off or unavailable"
            />
            <Tile
              label="No user result"
              value={formatCount(shownSummary.counts.primary_missing)}
              hint="Samples whose user's request was never recorded"
            />
            <Tile
              label="No copy result"
              value={formatCount(shownSummary.counts.mirror_missing)}
              hint="Samples neither declined nor with a recorded copy"
            />
          </div>
          <div className="grid gap-3 lg:grid-cols-2">
            <OutcomeTable summary={shownSummary} />
            <SuccessCard summary={shownSummary} />
          </div>
          <MetricsTable summary={shownSummary} />
          <TrendCharts summary={shownSummary} />
          <div className="grid gap-3 lg:grid-cols-2">
            <CountList
              title="Declined, by reason"
              rows={declines}
              empty="No sample was declined."
            />
            <CountList
              title="Copies, by how they ended"
              rows={statuses}
              empty="No copy ended yet."
            />
          </div>
          <div className="space-y-2">
            <div className="flex flex-wrap items-center gap-2">
              <h4 className="text-[12px] font-semibold text-gray-900">Break down by</h4>
              <div
                role="group"
                aria-label="Break down by"
                className="inline-flex overflow-hidden rounded-lg border border-gray-200 bg-white"
              >
                {BREAKDOWNS.map((option) => (
                  <button
                    key={option.key}
                    type="button"
                    aria-pressed={breakdown === option.key}
                    onClick={() => setBreakdown(option.key)}
                    className={`px-3 py-1 text-[12px] font-medium transition ${
                      breakdown === option.key
                        ? 'bg-gray-900 text-white'
                        : 'text-gray-600 hover:bg-gray-50'
                    }`}
                  >
                    {option.label}
                  </button>
                ))}
              </div>
            </div>
            <BreakdownTable
              rows={shownSummary.breakdowns[breakdown] ?? []}
              label={breakdownLabel}
            />
          </div>
        </div>
      )}
    </section>
  );
}
