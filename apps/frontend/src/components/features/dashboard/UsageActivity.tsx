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
  UsageActivityModel,
  UsageActivityPeriod,
} from '@/lib/api/user';

// The chart carries the recharts bundle; the card shows its figures first.
const SeriesChart = dynamic(() => import('@/components/features/console-shared/SeriesChart'), {
  ssr: false,
  loading: () => <div className="h-[200px] animate-pulse rounded bg-gray-50" />,
});

type Metric = 'requests' | 'tokens' | 'cost';
type View = 'chart' | 'table';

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

/** The spend of a day or a model, native first; never a USD alias read as another currency. */
function cost(source: UsageActivityDay | UsageActivityModel, money: ReturnType<typeof useMoney>) {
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

function periodLabel(period: UsageActivityPeriod, t: Translate): string {
  return period === '7d'
    ? t('dashboard.activity.period_7d', 'Last 7 days')
    : t('dashboard.activity.period_30d', 'Last 30 days');
}

/**
 * Home's activity card: the account's requests, tokens and spend over the last
 * 7 or 30 UTC days, day by day, as a chart or a table; how its requests ended
 * and how fast they were; and the models they asked for.
 *
 * The days are the figures the usage card adds up (`/user/usage`), from the
 * same daily rollup. The breakdown counts the period's newest requests, up to
 * the number the gateway reads; it says so when the period had more.
 */
export function UsageActivity(): JSX.Element {
  const t = useT();
  const titleId = useId();
  const [period, setPeriod] = useState<UsageActivityPeriod>('7d');
  const { data, isLoading, error } = useUsageActivity(period);
  const quiet = data ? data.days.every((day) => day.requests === 0) : false;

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

      {error && (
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
        </p>
      )}

      {!isLoading && data && !quiet && (
        <div className="space-y-6">
          <DailyFigure days={data.days} />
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

/** The days of the period, one metric at a time as a chart, or every metric as a table. */
function DailyFigure({ days }: { days: UsageActivityDay[] }): JSX.Element {
  const t = useT();
  const fmt = useFormatter();
  const money = useMoney();
  const [metric, setMetric] = useState<Metric>('requests');
  const [view, setView] = useState<View>('chart');
  // The days came with their currency; the page's own configuration may be older.
  const currency = money.sourceCurrency(days[0]);
  const formatCost = (value: number) => money.format(value, undefined, currency);

  const metrics: Record<
    Metric,
    {
      label: string;
      of: (day: UsageActivityDay) => number;
      format: (value: number) => string;
      tick: (value: number) => string;
    }
  > = {
    requests: {
      label: t('dashboard.activity.metric_requests', 'Requests'),
      of: (day) => day.requests,
      format: (value) => fmt.number(value),
      tick: (value) => fmt.number(value, COMPACT),
    },
    tokens: {
      label: t('dashboard.activity.metric_tokens', 'Tokens'),
      of: (day) => day.prompt_tokens + day.completion_tokens,
      format: (value) => fmt.number(value),
      tick: (value) => fmt.number(value, COMPACT),
    },
    cost: {
      label: t('dashboard.activity.metric_cost', 'Estimated cost'),
      of: (day) => cost(day, money),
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
        {/* Each choice of figure shows its total for the period: one row each
            on a phone, where three side by side would cut off a label or a
            month's token count, and side by side from sm up. */}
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
              <span className="block shrink-0 text-base font-semibold tabular-nums text-gray-900 sm:mt-0.5 sm:text-lg">
                {metrics[key].format(total(key))}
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

/** How the period's requests ended, how fast they were, and the models they asked for. */
function Breakdown({ breakdown }: { breakdown: UsageActivityBreakdown }): JSX.Element {
  const t = useT();
  const fmt = useFormatter();
  const money = useMoney();
  const { requests, ok, failed, queued } = breakdown;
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
            label={t('dashboard.activity.avg_latency', 'Average latency')}
            value={formatLatency(breakdown.avg_latency_ms)}
            detail={t('dashboard.activity.avg_latency_detail', 'of succeeded requests')}
          />
          <Figure
            label={t('dashboard.activity.avg_ttft', 'Time to first token')}
            value={formatLatency(breakdown.avg_ttft_ms)}
            detail={t('dashboard.activity.avg_ttft_detail', 'average of streamed requests')}
          />
        </div>
      </div>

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
                    {t('dashboard.activity.model_latency', 'Avg latency')}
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
                    <td className={TD}>{formatLatency(model.avg_latency_ms)}</td>
                    <td className={TD}>{fmt.number(model.prompt_tokens)}</td>
                    <td className={TD}>{fmt.number(model.completion_tokens)}</td>
                    <td className={`${TD} pr-4 sm:pr-6`}>{money.tokenCost(model)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </DragScrollArea>
        </div>
      )}
    </div>
  );
}
