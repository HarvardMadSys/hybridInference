'use client';

import { Fragment, useCallback, useEffect, useRef, useState } from 'react';
import {
  AdminRequestPerfDistribution,
  AdminRequestPerfGroup,
  AdminRequestPerfTrendSeries,
  type RequestOutcome,
  type RequestSource,
  getRecentRequestsPerformance,
  getRecentRequestsPerformanceTrend,
} from '@/lib/api/admin';
import { Select } from '@/components/ui/Select';
import { getErrorMessage } from '@/lib/utils/errors';
import { formatLatency } from '@/components/features/console-shared/format';
import { EndpointTrendCharts } from './EndpointTrendCharts';

type MetricKind = 'ms' | 'tps' | 'tokens';

function formatThroughput(tps?: number | null): string {
  if (tps == null) return '—';
  if (tps >= 1000) {
    const k = tps / 1000;
    // Tolerance rather than `tps % 1000 === 0`: these are floats, so an exact
    // thousand can arrive as 1000.0000000000001 and print as "1.0k".
    return `${k.toFixed(Math.abs(k - Math.round(k)) < 0.001 ? 0 : 1)}k`;
  }
  if (tps >= 100) return `${Math.round(tps)}`;
  return tps.toFixed(1);
}

/** Tokens per request: whole below a thousand, then "1.2k", "34k", "1.2M". */
function formatTokens(tokens?: number | null): string {
  if (tokens == null) return '—';
  // The unit is chosen on the rounded figure, so 999.6 reads "1.0k" and
  // 999,950 "1.0M" rather than "1000" and "1000k".
  if (tokens < 999.5) return `${Math.round(tokens)}`;
  if (tokens < 999_950) {
    const k = tokens / 1000;
    return `${k < 99.95 ? k.toFixed(1) : Math.round(k)}k`;
  }
  return `${(tokens / 1_000_000).toFixed(1)}M`;
}

function formatMetric(value: number | null | undefined, kind: MetricKind): string {
  if (kind === 'ms') return formatLatency(value);
  return kind === 'tps' ? formatThroughput(value) : formatTokens(value);
}

/**
 * The column groups after Reqs, in order: the two timings, then the shape of
 * the requests they were measured on. `title` explains a group whose samples
 * are not simply "every request".
 */
const METRIC_COLUMNS: ReadonlyArray<{
  key: keyof Pick<
    AdminRequestPerfGroup,
    | 'ttft_ms'
    | 'decode_throughput_tps'
    | 'prompt_tokens'
    | 'cache_read_tokens'
    | 'completion_tokens'
  >;
  label: string;
  kind: MetricKind;
  title?: string;
}> = [
  { key: 'ttft_ms', label: 'TTFT', kind: 'ms' },
  { key: 'decode_throughput_tps', label: 'Decode (tok/s)', kind: 'tps' },
  {
    key: 'prompt_tokens',
    label: 'Input (tok)',
    kind: 'tokens',
    title: 'Input tokens per request, cached tokens included',
  },
  {
    key: 'cache_read_tokens',
    label: 'Cached (tok)',
    kind: 'tokens',
    title: 'Input tokens read from cache per request, over the requests whose provider reported it',
  },
  {
    key: 'completion_tokens',
    label: 'Output (tok)',
    kind: 'tokens',
    title: 'Output tokens per request',
  },
];
const STAT_LABELS = ['Mean', 'Median', 'P10', 'P90'] as const;
// Model, Endpoint and Reqs, then four statistics per metric.
const COLUMN_COUNT = 3 + METRIC_COLUMNS.length * STAT_LABELS.length;

/** Mean / median / P10 / P90 cells for one metric of one served route. */
function MetricCells({
  dist,
  kind,
}: {
  // Undefined when the gateway predates the metric.
  dist: AdminRequestPerfDistribution | undefined;
  kind: MetricKind;
}) {
  // A group can have traffic but no measurable samples (e.g. every response
  // decoded in under the throughput floor), so render the whole metric as
  // undefined rather than four zeros.
  const values: Array<number | null> =
    dist && dist.count > 0 ? [dist.mean, dist.p50, dist.p10, dist.p90] : [null, null, null, null];
  return (
    <>
      {values.map((value, index) => (
        <td
          key={index}
          title={
            dist && index === 0
              ? `Measured on ${dist.count.toLocaleString()} request(s)`
              : undefined
          }
          className={`whitespace-nowrap px-2 py-2 text-right text-[11px] tabular-nums text-gray-700 ${
            index === 0 ? 'border-l border-gray-100' : ''
          }`}
        >
          {formatMetric(value, kind)}
        </td>
      ))}
    </>
  );
}

/**
 * Identity of a served route, for React keys and the per-route trend state.
 *
 * JSON rather than `model + '|' + endpoint`: both halves are free-form — an
 * admin-supplied route_id becomes the endpoint id verbatim — so a separator
 * that can appear inside either half makes ("a|b", "c") and ("a", "b|c") the
 * same key, and those two routes would then share expansion state and each
 * other's charts.
 */
export function routeKeyOf(route: { model_id: string; endpoint_id: string }): string {
  return JSON.stringify([route.model_id, route.endpoint_id]);
}

function sampleSummary(group: AdminRequestPerfGroup): string {
  const parts = [
    `TTFT measured on ${group.ttft_ms.count.toLocaleString()}`,
    `decode throughput on ${group.decode_throughput_tps.count.toLocaleString()}`,
  ];
  // A gateway older than the request shape sends neither figure.
  if (group.prompt_tokens) {
    parts.push(
      `token usage on ${group.prompt_tokens.count.toLocaleString()}`,
      `cached tokens on ${(group.cache_read_tokens?.count ?? 0).toLocaleString()}`,
    );
  }
  return `${group.request_count.toLocaleString()} successful streaming request(s); ${parts.join(', ')}`;
}

/**
 * The windows this panel can measure over, chosen in the panel rather than taken
 * from the tab's lookback selector.
 *
 * TTFT and decode throughput swing with load over hours, so the tab's default
 * week averages a bad afternoon away, and its 7/30/90d trends bucket six hours
 * to a day wide — too coarse to see the swing at all. The panel therefore
 * defaults to the last hour (5-minute buckets), so it opens on what is
 * happening now, and offers six hours (15-minute buckets), a day (an hourly
 * trend) and a week to compare against.
 *
 * No longer window: these scans hold the backend's one perf lock with no
 * statement budget, so a month-wide percentile scan would queue every other
 * admin's summary, trend and offload load behind it.
 */
type PerfWindow = { value: string; label: string; hours?: number; days?: number };
const PERF_WINDOWS: readonly PerfWindow[] = [
  { value: '1h', label: '1h', hours: 1 },
  { value: '6h', label: '6h', hours: 6 },
  { value: '24h', label: '24h', days: 1 },
  { value: '7d', label: '7d', days: 7 },
];
const DEFAULT_WINDOW = PERF_WINDOWS[0];
const WINDOW_OPTIONS = PERF_WINDOWS.map(({ value, label }) => ({ value, label }));

/** The query a window sends: `hours` for a sub-day window, otherwise `days`. */
function windowParams(perfWindow: PerfWindow): { days?: number; hours?: number } {
  return perfWindow.hours != null ? { hours: perfWindow.hours } : { days: perfWindow.days };
}

/**
 * Per-(model, endpoint) TTFT, decode-throughput and request-shape summary for
 * the Recent Requests tab. The shape (input, cached and output tokens per
 * request) sits beside the timings because it is what explains them: a route
 * is slow to its first token when its prompts are long and uncached.
 *
 * Follows the tab's user / model / type filters so the summary describes the
 * rows below it, but not its lookback: this panel measures over its own window
 * (`PERF_WINDOWS`, an hour by default). The outcome filter is not applied either: the backend always
 * scopes this view to successful streaming requests, since a failed, abandoned
 * or non-streamed request has no meaningful first-token or decode timing.
 */
export function RequestPerformancePanel({
  userFilter,
  sessionFilter,
  modelFilter,
  requestType,
  refreshKey = 0,
  outcome = 'all',
  source,
}: {
  userFilter: string;
  // The session the table is scoped to, or '' for all of them. Without it the
  // summary below a session-filtered table would keep averaging every other
  // conversation's requests into the numbers.
  sessionFilter: string;
  modelFilter: string;
  requestType: 'all' | 'chat' | 'embedding';
  refreshKey?: number;
  outcome?: RequestOutcome;
  // Whose requests the table lists (Recent Requests: `interactive`), so the
  // summary describes the same rows. Omitted: every source.
  source?: RequestSource;
}) {
  const [perfWindow, setPerfWindow] = useState<PerfWindow>(DEFAULT_WINDOW);
  const [groups, setGroups] = useState<AdminRequestPerfGroup[]>([]);
  const [truncated, setTruncated] = useState(false);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // Expanding a route reveals its trend, fetched for that route alone and kept
  // per route so reopening one is free. Keyed by model *and* endpoint: an
  // endpoint id is not unique on its own — an admin-supplied route_id is
  // per-model, and rows predating served_endpoint_id fall back to a shared
  // provider label — so keying on the endpoint alone would expand two models
  // together and show one of them the other's numbers.
  const [expanded, setExpanded] = useState<string | null>(null);
  const [trendByRoute, setTrendByRoute] = useState<
    Map<string, { series: AdminRequestPerfTrendSeries; bucketMinutes: number; days: number }>
  >(() => new Map());
  // Per route, not one shared marker: with two routes open, the first to answer
  // would otherwise clear the second's "loading" and show its error under the
  // second's chart — and, with the marker cleared, reopening the still-pending
  // route would fire a second copy of an expensive query.
  const [trendLoading, setTrendLoading] = useState<ReadonlySet<string>>(() => new Set());
  const [trendErrors, setTrendErrors] = useState<ReadonlyMap<string, string>>(() => new Map());

  // Monotonic id so a slow response issued under older filters can't overwrite
  // a newer one (the filters change as the admin types).
  const seqRef = useRef(0);
  // Last refreshKey acted on, so a reload driven by Refresh can be told apart
  // from one driven by a filter change: only the former bypasses the backend's
  // short-lived per-filter cache.
  const refreshKeyRef = useRef(refreshKey);
  // Monotonic id for trend fetches, bumped on every filter change, so a response
  // issued under filters that no longer apply is dropped instead of being shown.
  const trendSeqRef = useRef(0);
  // Set when a reload came from Refresh. The backend caches trends for ~20s per
  // filter tuple, so without this the chart opened right after a Refresh can be
  // older than the summary sitting above it.
  const trendNeedsRefreshRef = useRef(false);

  const load = useCallback(
    async (refresh: boolean) => {
      const seq = ++seqRef.current;
      setLoading(true);
      try {
        // Any trend in flight described the previous filters; bump the guard so
        // its response is discarded rather than restored into the new view.
        trendSeqRef.current += 1;
        trendNeedsRefreshRef.current = refresh;
        setExpanded(null);
        setTrendByRoute(new Map());
        setTrendLoading(new Set());
        setTrendErrors(new Map());
        const data = await getRecentRequestsPerformance({
          ...windowParams(perfWindow),
          userId: userFilter || undefined,
          sessionId: sessionFilter || undefined,
          modelId: modelFilter || undefined,
          requestType: requestType === 'all' ? undefined : requestType,
          source,
          refresh,
        });
        if (seq !== seqRef.current) return;
        setGroups(data.groups);
        setTruncated(data.truncated);
        setError(null);
      } catch (e) {
        // Reported inline rather than as a toast: this panel refetches on every
        // filter change, and a repeated toast per keystroke would bury the
        // list's own errors.
        if (seq === seqRef.current) {
          setError(getErrorMessage(e));
          setGroups([]);
          setTruncated(false);
        }
      } finally {
        if (seq === seqRef.current) setLoading(false);
      }
    },
    [perfWindow, userFilter, sessionFilter, modelFilter, requestType, source],
  );

  useEffect(() => {
    const isRefresh = refreshKey !== refreshKeyRef.current;
    refreshKeyRef.current = refreshKey;
    load(isRefresh);
  }, [load, refreshKey]);

  const toggleExpanded = useCallback(
    (group: AdminRequestPerfGroup) => {
      const routeKey = routeKeyOf(group);
      const next = expanded === routeKey ? null : routeKey;
      setExpanded(next);
      if (next === null || trendByRoute.has(routeKey) || trendLoading.has(routeKey)) return;

      const seq = trendSeqRef.current;
      // Every route's first fetch after a Refresh bypasses the backend cache;
      // trendByRoute was just cleared, so each route fetches exactly once and
      // the flag stands until the next filter-driven load clears it.
      const refresh = trendNeedsRefreshRef.current;
      setTrendLoading((prev) => new Set(prev).add(routeKey));
      setTrendErrors((prev) => {
        if (!prev.has(routeKey)) return prev;
        const next = new Map(prev);
        next.delete(routeKey);
        return next;
      });
      getRecentRequestsPerformanceTrend({
        ...windowParams(perfWindow),
        userId: userFilter || undefined,
        sessionId: sessionFilter || undefined,
        modelId: modelFilter || undefined,
        requestType: requestType === 'all' ? undefined : requestType,
        servedModel: group.model_id,
        servedEndpoint: group.endpoint_id,
        source,
        refresh,
      })
        .then((data) => {
          if (seq !== trendSeqRef.current) return;
          const series = data.series.find(
            (s) => s.model_id === group.model_id && s.endpoint_id === group.endpoint_id,
          );
          if (series) {
            setTrendByRoute((prev) =>
              new Map(prev).set(routeKey, {
                series,
                bucketMinutes: data.bucket_minutes,
                days: data.days,
              }),
            );
          }
        })
        .catch((e) => {
          if (seq !== trendSeqRef.current) return;
          setTrendErrors((prev) => new Map(prev).set(routeKey, getErrorMessage(e)));
        })
        .finally(() => {
          if (seq !== trendSeqRef.current) return;
          setTrendLoading((prev) => {
            const next = new Set(prev);
            next.delete(routeKey);
            return next;
          });
        });
    },
    [
      expanded,
      trendByRoute,
      trendLoading,
      perfWindow,
      userFilter,
      sessionFilter,
      modelFilter,
      requestType,
      source,
    ],
  );

  return (
    <div className="mt-4 rounded-2xl border border-gray-200 bg-white shadow-sm">
      <div className="flex flex-wrap items-start justify-between gap-3 border-b border-gray-100 px-4 py-3">
        <div>
          <h2 className="text-[14px] font-semibold text-gray-900">
            Per-endpoint TTFT, decode throughput &amp; request shape
          </h2>
          <p className="text-[11px] text-gray-400">
            Successful streaming requests over the last {perfWindow.label}, split by the model and
            endpoint that served them, with the tokens each request read and wrote. Select a route
            to see its timings over time
            {outcome !== 'all' ? ' (not narrowed by the outcome filter)' : ''}.
          </p>
        </div>
        <div className="flex items-center gap-2">
          {loading && (
            <span className="h-4 w-4 animate-spin rounded-full border-2 border-gray-200 border-t-gray-900" />
          )}
          <label className="flex select-none items-center gap-1.5 text-[12px] text-gray-600">
            Last
            <Select
              value={perfWindow.value}
              onValueChange={(next) =>
                setPerfWindow(PERF_WINDOWS.find((w) => w.value === next) ?? DEFAULT_WINDOW)
              }
              options={WINDOW_OPTIONS}
              aria-label="Performance window"
              size="sm"
              className="w-20"
            />
          </label>
        </div>
      </div>

      {error ? (
        <p className="px-4 py-6 text-center text-[13px] text-red-600">
          Failed to load per-endpoint performance: {error}
        </p>
      ) : groups.length === 0 ? (
        !loading && (
          <p className="px-4 py-6 text-center text-[13px] text-gray-400">
            No streaming requests matched these filters.
          </p>
        )
      ) : (
        <>
          {/* The cap keeps a long route list from dominating the tab, but an
              expanded chart is ~20rem on its own — leaving the cap in place
              scrolls every other route out of view, which is the comparison the
              panel exists for. */}
          <div className={`overflow-auto ${expanded ? 'max-h-[56rem]' : 'max-h-[22rem]'}`}>
            <table className="min-w-full">
              <thead className="sticky top-0 z-10 bg-gray-50/95 backdrop-blur">
                <tr className="border-b border-gray-200">
                  <th
                    rowSpan={2}
                    className="py-2 pl-4 pr-2 text-left text-[11px] font-medium uppercase tracking-wider text-gray-500"
                  >
                    Model
                  </th>
                  <th
                    rowSpan={2}
                    className="px-2 py-2 text-left text-[11px] font-medium uppercase tracking-wider text-gray-500"
                  >
                    Endpoint
                  </th>
                  <th
                    rowSpan={2}
                    className="px-2 py-2 text-right text-[11px] font-medium uppercase tracking-wider text-gray-500"
                  >
                    Reqs
                  </th>
                  {METRIC_COLUMNS.map((metric) => (
                    <th
                      key={metric.key}
                      colSpan={STAT_LABELS.length}
                      title={metric.title}
                      className="whitespace-nowrap border-l border-gray-200 px-2 pt-2 text-center text-[11px] font-medium uppercase tracking-wider text-gray-500"
                    >
                      {metric.label}
                    </th>
                  ))}
                </tr>
                <tr className="border-b border-gray-200">
                  {METRIC_COLUMNS.map((metric) =>
                    STAT_LABELS.map((label, index) => (
                      <th
                        key={`${metric.key}-${label}`}
                        className={`px-2 pb-2 text-right text-[10px] font-medium uppercase tracking-wider text-gray-400 ${
                          index === 0 ? 'border-l border-gray-200' : ''
                        }`}
                      >
                        {label}
                      </th>
                    )),
                  )}
                </tr>
              </thead>
              <tbody>
                {groups.map((group) => {
                  const routeKey = routeKeyOf(group);
                  const isExpanded = expanded === routeKey;
                  const routeTrend = trendByRoute.get(routeKey);
                  const routeError = trendErrors.get(routeKey);
                  return (
                    <Fragment key={routeKey}>
                      <tr
                        className="cursor-pointer border-b border-gray-100 last:border-b-0 hover:bg-gray-50/60"
                        onClick={() => toggleExpanded(group)}
                        onKeyDown={(event) => {
                          if (event.key === 'Enter' || event.key === ' ') {
                            event.preventDefault();
                            toggleExpanded(group);
                          }
                        }}
                        tabIndex={0}
                        role="button"
                        aria-expanded={isExpanded}
                        aria-label={`Show the last ${perfWindow.label} trend for ${group.endpoint_id}`}
                      >
                        <td
                          className="max-w-[180px] truncate py-2 pl-4 pr-2 text-[12px] font-medium text-gray-900"
                          title={group.model_id}
                        >
                          {group.model_id}
                        </td>
                        <td
                          className="max-w-[200px] truncate px-2 py-2 font-mono text-[11px] text-gray-600"
                          title={group.endpoint_id}
                        >
                          {group.endpoint_id}
                        </td>
                        <td
                          className="whitespace-nowrap px-2 py-2 text-right text-[11px] tabular-nums text-gray-700"
                          title={sampleSummary(group)}
                        >
                          {group.request_count.toLocaleString()}
                        </td>
                        {METRIC_COLUMNS.map((metric) => (
                          <MetricCells
                            key={metric.key}
                            dist={group[metric.key]}
                            kind={metric.kind}
                          />
                        ))}
                      </tr>
                      {isExpanded && (
                        <tr className="border-b border-gray-100 bg-gray-50/40">
                          <td colSpan={COLUMN_COUNT} className="px-4 py-3">
                            {trendLoading.has(routeKey) && !routeTrend ? (
                              <p className="py-6 text-center text-[12px] text-gray-400">
                                Loading trend…
                              </p>
                            ) : routeError && !routeTrend ? (
                              <p className="py-6 text-center text-[12px] text-red-600">
                                Failed to load the trend: {routeError}
                              </p>
                            ) : routeTrend ? (
                              <EndpointTrendCharts
                                series={routeTrend.series}
                                bucketMinutes={routeTrend.bucketMinutes}
                                days={routeTrend.days}
                              />
                            ) : (
                              <p className="py-6 text-center text-[12px] text-gray-400">
                                No measurable traffic for this route in the window.
                              </p>
                            )}
                          </td>
                        </tr>
                      )}
                    </Fragment>
                  );
                })}
              </tbody>
            </table>
          </div>
          {truncated && (
            <p className="border-t border-gray-100 px-4 py-2 text-[11px] text-gray-400">
              Showing the {groups.length.toLocaleString()} busiest model/endpoint pairs; quieter
              ones are omitted.
            </p>
          )}
        </>
      )}
    </div>
  );
}
