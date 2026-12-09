'use client';

import dynamic from 'next/dynamic';
import { useId, useState, type ReactNode } from 'react';
import clsx from 'clsx';
import { useUsageActivity } from '@/lib/hooks';
import { useMoney } from '@/lib/hooks/useMoney';
import { useT, type Translate } from '@/components/providers/useT';
import { useFormatter, type Formatter } from '@/lib/i18n/useFormatter';
import { fill } from '@/lib/utils/interpolate';
import { Select } from '@/components/ui/Select';
import { DragScrollArea } from '@/components/ui/DragScrollArea';
import { formatLatency } from '@/components/features/console-shared/format';
import type {
  UsageActivityBreakdown,
  UsageActivityDay,
  UsageActivityFailure,
  UsageActivityKey,
  UsageActivityPeriod,
  UsageActivityTotals,
} from '@/lib/api/user';

// The chart carries the recharts bundle; the card shows its figures first.
const SeriesChart = dynamic(() => import('@/components/features/console-shared/SeriesChart'), {
  ssr: false,
  loading: () => <div className="h-[200px] animate-pulse rounded bg-gray-50" />,
});

type Metric = 'requests' | 'tokens' | 'cost';
type View = 'chart' | 'table';

/** How many UTC days each period has: its days, and the days before it it is compared with. */
const PERIOD_DAYS: Record<UsageActivityPeriod, number> = { '7d': 7, '30d': 30 };

/** An amount on the axis of the chart: short, as 1.35K, for the axis has room for little. */
const COMPACT: Intl.NumberFormatOptions = {
  notation: 'compact',
  minimumFractionDigits: 0,
  maximumFractionDigits: 2,
};

const SEGMENT = 'rounded px-2.5 py-1 text-xs font-medium transition';
const SEGMENT_ON = 'bg-white text-gray-900 shadow-sm';
const SEGMENT_OFF = 'text-gray-500 hover:text-gray-900';

const TH = 'px-3 py-2 text-right text-xs font-medium uppercase tracking-wider text-gray-500';
const TH_FIRST =
  'py-2 pl-4 pr-3 text-left text-xs font-medium uppercase tracking-wider text-gray-500 sm:pl-6';
const TD = 'whitespace-nowrap px-3 py-2 text-right text-sm tabular-nums text-gray-700';
const TD_FIRST = 'py-2 pl-4 pr-3 text-left text-sm text-gray-900 sm:pl-6';

/** `part / whole` within [0, 1]; 0 when there is no whole. */
function share(part: number, whole: number): number {
  return whole > 0 ? Math.min(Math.max(part / whole, 0), 1) : 0;
}

/** A day's place on the axis and in the table: its UTC date, as "Dec 9". */
function dayLabel(day: UsageActivityDay, fmt: Formatter): string {
  return fmt.date(day.bucket, { month: 'short', day: 'numeric', timeZone: 'UTC' });
}

/** The spend of a day, a span or a group, native first; never a USD alias read as another currency. */
function cost(source: object, money: ReturnType<typeof useMoney>) {
  return money.amount(source, 'cost') ?? 0;
}

/**
 * A share in words, "98.5%", to a tenth of a percent and rounded down: a share
 * short of the whole never reads as 100%.
 */
function percent(value: number, fmt: Formatter): string {
  return fmt.number(Math.floor(value * 1000) / 1000, {
    style: 'percent',
    minimumFractionDigits: 0,
    maximumFractionDigits: 1,
  });
}

/** A speed in tokens a second: "41.3 tok/s", whole from 100 up. */
function speed(value: number | null | undefined, t: Translate, fmt: Formatter): string {
  if (value == null) return '—';
  return fill(t('dashboard.activity.speed', '{value} tok/s'), {
    value: fmt.number(value, { maximumFractionDigits: value >= 100 ? 0 : 1 }),
  });
}

/**
 * What a failed request's status says, in a few words and a sentence: from its
 * status alone, never from what the request or its answer held.
 */
function failureReason(status: number, t: Translate): { label: string; hint: string } {
  if (status === 400 || status === 422) {
    return {
      label: t('dashboard.activity.status_invalid', 'Invalid request'),
      hint: t(
        'dashboard.activity.status_invalid_hint',
        'A parameter was missing or not one the model accepts.',
      ),
    };
  }
  if (status === 401 || status === 403) {
    return {
      label: t('dashboard.activity.status_denied', 'Not allowed'),
      hint: t(
        'dashboard.activity.status_denied_hint',
        'The API key was not accepted, or may not use this model.',
      ),
    };
  }
  if (status === 404) {
    return {
      label: t('dashboard.activity.status_not_found', 'Not found'),
      hint: t('dashboard.activity.status_not_found_hint', 'No such model or endpoint.'),
    };
  }
  if (status === 408 || status === 504) {
    return {
      label: t('dashboard.activity.status_timeout', 'Timed out'),
      hint: t('dashboard.activity.status_timeout_hint', 'The model took too long to answer.'),
    };
  }
  if (status === 413) {
    return {
      label: t('dashboard.activity.status_too_large', 'Too large'),
      hint: t(
        'dashboard.activity.status_too_large_hint',
        'The request was larger than the model or the gateway accepts.',
      ),
    };
  }
  if (status === 429) {
    return {
      label: t('dashboard.activity.status_limited', 'Limit reached'),
      hint: t(
        'dashboard.activity.status_limited_hint',
        'A rate, concurrency or spending limit was reached.',
      ),
    };
  }
  if (status === 499) {
    return {
      label: t('dashboard.activity.status_cancelled', 'Cancelled'),
      hint: t(
        'dashboard.activity.status_cancelled_hint',
        'The client closed the connection before the answer was complete.',
      ),
    };
  }
  if (status >= 500) {
    return {
      label: t('dashboard.activity.status_server', 'Server error'),
      hint: t(
        'dashboard.activity.status_server_hint',
        "The gateway or the model's provider failed to answer.",
      ),
    };
  }
  return {
    label: t('dashboard.activity.status_other', 'Request refused'),
    hint: t('dashboard.activity.status_other_hint', 'The gateway did not accept the request.'),
  };
}

function periodLabel(period: UsageActivityPeriod, t: Translate): string {
  return period === '7d'
    ? t('dashboard.activity.period_7d', 'Last 7 days')
    : t('dashboard.activity.period_30d', 'Last 30 days');
}

/**
 * Home's activity card: the account's requests, tokens and spend over the last
 * 7 or 30 UTC days, day by day, as a chart or a table, each total beside how it
 * moved from the as many days before; how its requests ended, why the failed
 * ones failed, and how fast they were; and the models and API keys they used.
 *
 * The days are the figures the usage card adds up (`/user/usage`), from the
 * same daily rollup. The breakdown counts the period's newest requests, up to
 * the number the gateway reads; it says so when the period had more. All of it
 * comes from what the gateway records of a request (its model, key, status,
 * timings, tokens and cost), never from what the request or its answer said.
 */
export function UsageActivity(): JSX.Element {
  const t = useT();
  const fmt = useFormatter();
  const titleId = useId();
  const [period, setPeriod] = useState<UsageActivityPeriod>('7d');
  const { data, isLoading, error } = useUsageActivity(period);
  const quiet = data ? data.days.every((day) => day.requests === 0) : false;
  const days = fmt.number(PERIOD_DAYS[period]);

  return (
    <section
      aria-labelledby={titleId}
      className="rounded-xl bg-white p-4 shadow-sm ring-1 ring-gray-200 sm:p-6"
    >
      <div className="mb-4 flex items-start justify-between gap-3">
        <div className="min-w-0">
          <h2
            id={titleId}
            className="text-base font-semibold tracking-tight text-gray-900 sm:text-lg"
          >
            {t('dashboard.activity.title', 'Activity')}
          </h2>
          <p className="mt-0.5 text-xs text-gray-500">
            {t('dashboard.activity.subtitle', 'By UTC day, today included.')}
            {data?.previous && !quiet && (
              <>
                {' '}
                {fill(
                  t(
                    'dashboard.activity.subtitle_compare',
                    'Changes compare with the {days} days before.',
                  ),
                  { days },
                )}
              </>
            )}
          </p>
        </div>
        <Select<UsageActivityPeriod>
          value={period}
          onValueChange={setPeriod}
          options={[
            { value: '7d', label: periodLabel('7d', t) },
            { value: '30d', label: periodLabel('30d', t) },
          ]}
          aria-label={t('dashboard.activity.period', 'Activity period')}
          className="w-36 shrink-0"
        />
      </div>

      {/* A failed refresh keeps the figures it had: only nothing to show is a failure. */}
      {error && !data && (
        <div className="rounded-md bg-red-50 px-4 py-3 text-red-700 ring-1 ring-inset ring-red-200">
          {t(
            'dashboard.activity.load_failed',
            'Failed to load your activity. Please try again later.',
          )}
        </div>
      )}

      {isLoading && (
        <div className="flex justify-center py-8">
          <div className="h-8 w-8 animate-spin rounded-full border-4 border-gray-300 border-t-blue-600"></div>
        </div>
      )}

      {!isLoading && data && quiet && (
        <p className="py-8 text-center text-sm text-gray-500">
          {t('dashboard.activity.empty', 'No requests in this period.')}
          {data.previous && data.previous.requests > 0 && (
            <>
              {' '}
              {fill(t('dashboard.activity.empty_before', 'The {days} days before had {count}.'), {
                days,
                count: fmt.number(data.previous.requests),
              })}
            </>
          )}
        </p>
      )}

      {!isLoading && data && !quiet && (
        <div className="space-y-6">
          <DailyFigure days={data.days} previous={data.previous} period={period} />
          {data.breakdown ? (
            data.breakdown.requests > 0 && <Breakdown breakdown={data.breakdown} />
          ) : (
            <p className="rounded-md bg-gray-50 px-4 py-3 text-sm text-gray-600 ring-1 ring-inset ring-gray-200">
              {t(
                'dashboard.activity.breakdown_unavailable',
                'How your requests ended could not be read just now. It will be read again shortly.',
              )}
            </p>
          )}
        </div>
      )}
    </section>
  );
}

/**
 * How a total moved from the as many days before: up or down by a share (rounded
 * down, so a small move never reads as a larger one), new, or unchanged. Nothing
 * when both are 0. The arrow is for the eye; the words are what is read out.
 */
function Change({
  now,
  before,
  period,
}: {
  now: number;
  before: number;
  period: UsageActivityPeriod;
}): JSX.Element | null {
  const t = useT();
  const fmt = useFormatter();
  if (now === 0 && before === 0) return null;
  const days = fmt.number(PERIOD_DAYS[period]);
  let shown: string;
  let said: string;
  if (before === 0) {
    shown = t('dashboard.activity.change_new', 'New');
    said = fill(t('dashboard.activity.change_new_said', 'None in the {days} days before'), {
      days,
    });
  } else if (now === before) {
    shown = t('dashboard.activity.change_same', 'Unchanged');
    said = fill(t('dashboard.activity.change_same_said', 'The same as the {days} days before'), {
      days,
    });
  } else {
    const moved = Math.abs(now - before) / before;
    const share =
      moved < 0.01
        ? `<${fmt.number(0.01, { style: 'percent' })}`
        : fmt.number(Math.floor(moved * 100) / 100, { style: 'percent' });
    shown = `${now > before ? '▲' : '▼'} ${share}`;
    said = fill(
      now > before
        ? t('dashboard.activity.change_up_said', 'Up {share} on the {days} days before')
        : t('dashboard.activity.change_down_said', 'Down {share} on the {days} days before'),
      { share, days },
    );
  }
  return (
    <span className="block text-xs font-normal text-gray-500" title={said}>
      <span aria-hidden="true">{shown}</span>
      <span className="sr-only">{said}</span>
    </span>
  );
}

/** The days of the period, one metric at a time as a chart, or every metric as a table. */
function DailyFigure({
  days,
  previous,
  period,
}: {
  days: UsageActivityDay[];
  previous?: UsageActivityTotals | null;
  period: UsageActivityPeriod;
}): JSX.Element {
  const t = useT();
  const fmt = useFormatter();
  const money = useMoney();
  const [metric, setMetric] = useState<Metric>('requests');
  const [view, setView] = useState<View>('chart');
  // The days came with their currency; the page's own configuration may be older.
  const currency = money.sourceCurrency(days[0]);
  const formatCost = (value: number) => money.format(value, undefined, currency);

  // Each figure is read off a day, or off the days before taken together.
  const metrics: Record<
    Metric,
    {
      label: string;
      of: (span: UsageActivityDay | UsageActivityTotals) => number;
      format: (value: number) => string;
      tick: (value: number) => string;
    }
  > = {
    requests: {
      label: t('dashboard.activity.metric_requests', 'Requests'),
      of: (span) => span.requests,
      format: (value) => fmt.number(value),
      tick: (value) => fmt.number(value, COMPACT),
    },
    tokens: {
      label: t('dashboard.activity.metric_tokens', 'Tokens'),
      of: (span) => span.prompt_tokens + span.completion_tokens,
      format: (value) => fmt.number(value),
      tick: (value) => fmt.number(value, COMPACT),
    },
    cost: {
      label: t('dashboard.activity.metric_cost', 'Estimated cost'),
      of: (span) => cost(span, money),
      format: formatCost,
      tick: (value) => money.format(value, COMPACT, currency),
    },
  };
  const shown = metrics[metric];
  const daysTable = t('dashboard.activity.days_table', 'Activity by day');
  const total = (key: Metric) => days.reduce((sum, day) => sum + metrics[key].of(day), 0);
  const views: ReadonlyArray<[View, string]> = [
    ['chart', t('dashboard.activity.view_chart', 'Chart')],
    ['table', t('dashboard.activity.view_table', 'Table')],
  ];

  return (
    <div>
      <div className="flex flex-wrap items-end justify-between gap-3">
        {/* Each choice of figure shows its total for the period and how it
            moved: one row each on a phone, where three side by side would cut
            off a label or a month's token count, and side by side from sm up. */}
        <div
          role="group"
          aria-label={t('dashboard.activity.metric', 'Figure shown')}
          className="grid w-full grid-cols-1 gap-2 sm:w-auto sm:grid-cols-3"
        >
          {(Object.keys(metrics) as Metric[]).map((key) => (
            <button
              key={key}
              type="button"
              aria-pressed={view === 'chart' && metric === key}
              onClick={() => {
                setMetric(key);
                setView('chart');
              }}
              className={clsx(
                'flex min-w-0 items-baseline justify-between gap-3 rounded-lg px-3 py-2 text-left ring-1 ring-inset transition sm:block',
                view === 'chart' && metric === key
                  ? 'bg-blue-50 ring-blue-200'
                  : 'ring-gray-200 hover:bg-gray-50',
              )}
            >
              <span className="block min-w-0 truncate text-xs font-medium text-gray-500">
                {metrics[key].label}
              </span>
              <span className="block shrink-0 text-right sm:mt-0.5 sm:text-left">
                <span className="block text-base font-semibold tabular-nums text-gray-900 sm:text-lg">
                  {metrics[key].format(total(key))}
                </span>
                {previous && (
                  <Change now={total(key)} before={metrics[key].of(previous)} period={period} />
                )}
              </span>
            </button>
          ))}
        </div>
        <div
          role="group"
          aria-label={t('dashboard.activity.view', 'Show the days as')}
          className="inline-flex rounded-md border border-gray-200 bg-gray-50 p-0.5"
        >
          {views.map(([key, label]) => (
            <button
              key={key}
              type="button"
              aria-pressed={view === key}
              onClick={() => setView(key)}
              className={`${SEGMENT} ${view === key ? SEGMENT_ON : SEGMENT_OFF}`}
            >
              {label}
            </button>
          ))}
        </div>
      </div>

      <div className="mt-4">
        {view === 'chart' ? (
          <SeriesChart
            kind="bar"
            points={days.map((day) => ({ label: dayLabel(day, fmt), value: shown.of(day) }))}
            name={shown.label}
            formatValue={shown.format}
            formatTick={shown.tick}
            height={200}
          />
        ) : (
          <DragScrollArea className="-mx-4 sm:-mx-6" ariaLabel={daysTable}>
            <table className="min-w-full" aria-label={daysTable}>
              <thead>
                <tr className="border-b border-gray-200">
                  <th scope="col" className={TH_FIRST}>
                    {t('dashboard.activity.day', 'Day (UTC)')}
                  </th>
                  <th scope="col" className={TH}>
                    {metrics.requests.label}
                  </th>
                  <th scope="col" className={TH}>
                    {t('dashboard.activity.input_tokens', 'Input tokens')}
                  </th>
                  <th scope="col" className={TH}>
                    {t('dashboard.activity.output_tokens', 'Output tokens')}
                  </th>
                  <th scope="col" className={`${TH} pr-4 sm:pr-6`}>
                    {metrics.cost.label}
                  </th>
                </tr>
              </thead>
              <tbody>
                {/* Newest first: the day a reader usually looks for. */}
                {[...days].reverse().map((day) => (
                  <tr key={day.bucket} className="border-b border-gray-100 last:border-b-0">
                    <td className={TD_FIRST}>{dayLabel(day, fmt)}</td>
                    <td className={TD}>{fmt.number(day.requests)}</td>
                    <td className={TD}>{fmt.number(day.prompt_tokens)}</td>
                    <td className={TD}>{fmt.number(day.completion_tokens)}</td>
                    <td className={`${TD} pr-4 sm:pr-6`}>{formatCost(cost(day, money))}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </DragScrollArea>
        )}
      </div>
    </div>
  );
}

/** One figure of the breakdown: a label, the figure, and a line under it. */
function Figure({
  label,
  value,
  detail,
  tone,
}: {
  label: string;
  value: string;
  detail?: ReactNode;
  tone?: 'good' | 'bad';
}): JSX.Element {
  return (
    <div className="min-w-0">
      <div className="text-xs font-medium text-gray-500">{label}</div>
      <div
        className={clsx(
          'mt-1 break-words text-xl font-semibold tabular-nums tracking-tight',
          tone === 'good' ? 'text-emerald-700' : tone === 'bad' ? 'text-red-600' : 'text-gray-900',
        )}
      >
        {value}
      </div>
      {detail ? <div className="mt-0.5 text-xs text-gray-500">{detail}</div> : null}
    </div>
  );
}

/**
 * How the period's requests ended and why the failed ones failed, how fast they
 * were, and the models and API keys they used.
 */
function Breakdown({ breakdown }: { breakdown: UsageActivityBreakdown }): JSX.Element {
  const t = useT();
  const fmt = useFormatter();
  const money = useMoney();
  const { requests, ok, failed, queued } = breakdown;
  const failures = breakdown.failures ?? [];
  const keys = breakdown.keys ?? [];
  const modelsTable = t('dashboard.activity.models_table', 'Requests by model');
  const parts: ReadonlyArray<[number, string]> = [
    [ok, 'bg-emerald-500'],
    [failed, 'bg-red-500'],
    [queued, 'bg-amber-400'],
  ];

  return (
    <div className="space-y-6 border-t border-gray-200 pt-5">
      <div>
        <h3 className="text-sm font-semibold text-gray-900">
          {t('dashboard.activity.outcomes_title', 'How your requests ended')}
        </h3>
        {breakdown.capped && (
          <p className="mt-0.5 text-xs text-gray-500">
            {fill(
              t(
                'dashboard.activity.capped',
                'Counts your newest {count} requests of this period, which had more.',
              ),
              { count: fmt.number(breakdown.window) },
            )}
          </p>
        )}
        {/* Decorative: the figures under it say the same. */}
        <div aria-hidden="true" className="mt-3 flex h-2 overflow-hidden rounded-full bg-gray-100">
          {parts.map(([count, color]) =>
            count > 0 ? (
              <div
                key={color}
                className={color}
                style={{ width: `${share(count, requests) * 100}%` }}
              />
            ) : null,
          )}
        </div>
        <div className="mt-4 grid grid-cols-2 gap-x-6 gap-y-4 lg:grid-cols-4">
          <Figure
            label={t('dashboard.activity.succeeded', 'Succeeded')}
            value={percent(share(ok, requests), fmt)}
            detail={fill(t('dashboard.activity.of_requests', '{count} of {total} requests'), {
              count: fmt.number(ok),
              total: fmt.number(requests),
            })}
            tone="good"
          />
          <Figure
            label={t('dashboard.activity.failed', 'Failed')}
            value={fmt.number(failed)}
            detail={
              queued > 0
                ? fill(t('dashboard.activity.queued', 'Model queued: {count}'), {
                    count: fmt.number(queued),
                  })
                : undefined
            }
            tone={failed > 0 ? 'bad' : undefined}
          />
          <Figure
            label={t('dashboard.activity.median_latency', 'Median latency')}
            value={formatLatency(breakdown.p50_latency_ms)}
            detail={
              breakdown.p95_latency_ms != null
                ? fill(
                    t('dashboard.activity.latency_p95', '95% of succeeded requests within {value}'),
                    { value: formatLatency(breakdown.p95_latency_ms) },
                  )
                : t('dashboard.activity.of_succeeded', 'of succeeded requests')
            }
          />
          <Figure
            label={t('dashboard.activity.median_ttft', 'Median time to first token')}
            value={formatLatency(breakdown.p50_ttft_ms)}
            detail={
              breakdown.p95_ttft_ms != null
                ? fill(
                    t('dashboard.activity.ttft_p95', '95% of streamed requests within {value}'),
                    { value: formatLatency(breakdown.p95_ttft_ms) },
                  )
                : t('dashboard.activity.of_streamed', 'of streamed requests')
            }
          />
        </div>
      </div>

      {failures.length > 0 && <Failures failures={failures} failed={failed} />}

      {breakdown.models.length > 0 && (
        <div>
          <h3 className="text-sm font-semibold text-gray-900">
            {t('dashboard.activity.models_title', 'Models')}
          </h3>
          <DragScrollArea className="-mx-4 mt-2 sm:-mx-6" ariaLabel={modelsTable}>
            <table className="min-w-full" aria-label={modelsTable}>
              <thead>
                <tr className="border-b border-gray-200">
                  <th scope="col" className={TH_FIRST}>
                    {t('dashboard.activity.model', 'Model')}
                  </th>
                  <th scope="col" className={TH}>
                    {t('dashboard.activity.metric_requests', 'Requests')}
                  </th>
                  <th scope="col" className={TH}>
                    {t('dashboard.activity.failed', 'Failed')}
                  </th>
                  <th scope="col" className={TH}>
                    {t('dashboard.activity.median_latency', 'Median latency')}
                  </th>
                  <th scope="col" className={TH}>
                    {t('dashboard.activity.output_speed', 'Output speed')}
                  </th>
                  <th scope="col" className={TH}>
                    {t('dashboard.activity.input_tokens', 'Input tokens')}
                  </th>
                  <th scope="col" className={TH}>
                    {t('dashboard.activity.output_tokens', 'Output tokens')}
                  </th>
                  <th scope="col" className={`${TH} pr-4 sm:pr-6`}>
                    {t('dashboard.activity.metric_cost', 'Estimated cost')}
                  </th>
                </tr>
              </thead>
              <tbody>
                {breakdown.models.map((model) => (
                  <tr key={model.model_id} className="border-b border-gray-100 last:border-b-0">
                    <td
                      className={clsx(TD_FIRST, 'max-w-[16rem] truncate font-mono text-xs')}
                      title={model.model_id}
                    >
                      {model.model_id}
                    </td>
                    <td className={TD}>{fmt.number(model.requests)}</td>
                    <td className={TD}>
                      <span className={model.failed > 0 ? 'text-red-600' : undefined}>
                        {fmt.number(model.failed)}
                      </span>
                      {model.queued > 0 && (
                        <span className="text-xs text-gray-500">
                          {' · '}
                          {fill(t('dashboard.activity.model_queued', '{count} queued'), {
                            count: fmt.number(model.queued),
                          })}
                        </span>
                      )}
                    </td>
                    <td className={TD}>{formatLatency(model.p50_latency_ms)}</td>
                    <td className={TD}>{speed(model.output_tokens_per_sec, t, fmt)}</td>
                    <td className={TD}>{fmt.number(model.prompt_tokens)}</td>
                    <td className={TD}>{fmt.number(model.completion_tokens)}</td>
                    <td className={`${TD} pr-4 sm:pr-6`}>{money.tokenCost(model)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </DragScrollArea>
          <p className="mt-2 text-xs text-gray-500">
            {t(
              'dashboard.activity.speed_note',
              'Output speed is the median of streamed answers long enough to measure, in tokens a second after the first.',
            )}
          </p>
        </div>
      )}

      {/* One key says nothing the totals above do not. */}
      {keys.length > 1 && <Keys keys={keys} />}
    </div>
  );
}

/** Why the failed requests failed: each status, what it means, and how many ended with it. */
function Failures({
  failures,
  failed,
}: {
  failures: UsageActivityFailure[];
  failed: number;
}): JSX.Element {
  const t = useT();
  const fmt = useFormatter();

  return (
    <div>
      <h3 className="text-sm font-semibold text-gray-900">
        {t('dashboard.activity.failures_title', 'Why requests failed')}
      </h3>
      <ul className="mt-2 divide-y divide-gray-100 rounded-lg ring-1 ring-inset ring-gray-200">
        {failures.map((failure) => {
          const { label, hint } = failureReason(failure.status_code, t);
          return (
            <li
              key={failure.status_code}
              className="flex items-start justify-between gap-3 px-3 py-2"
            >
              <div className="min-w-0">
                <div className="text-sm text-gray-900">
                  <span className="mr-2 rounded bg-red-50 px-1.5 py-0.5 font-mono text-xs text-red-700">
                    {failure.status_code}
                  </span>
                  {label}
                </div>
                <div className="mt-0.5 text-xs text-gray-500">{hint}</div>
              </div>
              <div className="shrink-0 text-right text-sm tabular-nums text-gray-700">
                {fmt.number(failure.requests)}
                <div className="text-xs text-gray-500">
                  {percent(share(failure.requests, failed), fmt)}
                </div>
              </div>
            </li>
          );
        })}
      </ul>
    </div>
  );
}

/** A key's place in the table: its name and prefix, or what the requests without one were. */
function KeyName({ entry }: { entry: UsageActivityKey }): JSX.Element {
  const t = useT();
  if (entry.source === 'no_key') {
    return <>{t('dashboard.activity.key_none', 'Without an API key')}</>;
  }
  if (entry.source === 'other') {
    return <>{t('dashboard.activity.key_other', 'Deleted or other keys')}</>;
  }
  return (
    <span className="inline-flex min-w-0 max-w-[18rem] items-baseline gap-2">
      <span
        className={clsx('truncate', !entry.name && 'italic text-gray-500')}
        title={entry.name ?? undefined}
      >
        {entry.name ?? t('dashboard.keys.unnamed', 'Unnamed key')}
      </span>
      {entry.key_prefix && (
        <span className="shrink-0 font-mono text-xs text-gray-500">{entry.key_prefix}…</span>
      )}
      {entry.active === false && (
        <span className="shrink-0 rounded bg-gray-100 px-1.5 py-0.5 text-xs text-gray-600">
          {t('dashboard.keys.status_revoked', 'revoked')}
        </span>
      )}
    </span>
  );
}

/** The requests of each API key, the highest cost first. */
function Keys({ keys }: { keys: UsageActivityKey[] }): JSX.Element {
  const t = useT();
  const fmt = useFormatter();
  const money = useMoney();
  const keysTable = t('dashboard.activity.keys_table', 'Requests by API key');

  return (
    <div>
      <h3 className="text-sm font-semibold text-gray-900">
        {t('dashboard.activity.keys_title', 'API keys')}
      </h3>
      <DragScrollArea className="-mx-4 mt-2 sm:-mx-6" ariaLabel={keysTable}>
        <table className="min-w-full" aria-label={keysTable}>
          <thead>
            <tr className="border-b border-gray-200">
              <th scope="col" className={TH_FIRST}>
                {t('dashboard.activity.key', 'API key')}
              </th>
              <th scope="col" className={TH}>
                {t('dashboard.activity.metric_requests', 'Requests')}
              </th>
              <th scope="col" className={TH}>
                {t('dashboard.activity.failed', 'Failed')}
              </th>
              <th scope="col" className={TH}>
                {t('dashboard.activity.input_tokens', 'Input tokens')}
              </th>
              <th scope="col" className={TH}>
                {t('dashboard.activity.output_tokens', 'Output tokens')}
              </th>
              <th scope="col" className={`${TH} pr-4 sm:pr-6`}>
                {t('dashboard.activity.metric_cost', 'Estimated cost')}
              </th>
            </tr>
          </thead>
          <tbody>
            {keys.map((entry) => (
              <tr
                key={`${entry.source}:${entry.key_prefix ?? ''}`}
                className="border-b border-gray-100 last:border-b-0"
              >
                <td className={clsx(TD_FIRST, 'whitespace-nowrap')}>
                  <KeyName entry={entry} />
                </td>
                <td className={TD}>{fmt.number(entry.requests)}</td>
                <td className={TD}>
                  <span className={entry.failed > 0 ? 'text-red-600' : undefined}>
                    {fmt.number(entry.failed)}
                  </span>
                </td>
                <td className={TD}>{fmt.number(entry.prompt_tokens)}</td>
                <td className={TD}>{fmt.number(entry.completion_tokens)}</td>
                <td className={`${TD} pr-4 sm:pr-6`}>{money.tokenCost(entry)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </DragScrollArea>
    </div>
  );
}
