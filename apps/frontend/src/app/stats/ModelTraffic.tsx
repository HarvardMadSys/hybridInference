'use client';

import { useState, type KeyboardEvent, type PointerEvent } from 'react';
import { useTheme } from '@/components/providers/ThemeProvider';
import type { ModelTraffic, PublicStats } from '@/lib/api/publicStats';
import { fill } from '@/lib/utils/interpolate';
import { KIND_COLORS, type Appearance } from './format';
import { useStatsFormat, type StatsFormat } from './useStatsFormat';

type Metric = 'tokens' | 'requests';

/**
 * The columns of the table, shared by every row so they line up: on a phone the
 * model and its total, with the day bars across the row below; from `sm` the
 * model, total, share and bars side by side.
 */
const COLUMNS =
  'grid grid-cols-[minmax(0,1fr)_auto] items-center gap-x-4 sm:grid-cols-[minmax(0,13rem)_5.5rem_4rem_minmax(0,1fr)]';

const BAR = KIND_COLORS.coding;
/** The day under the pointer stands out from the card: darker on light, lighter on dark. */
const BAR_ACTIVE: Record<Appearance, string> = { light: '#1b4f8f', dark: '#9dc8f7' };

function daily(series: ModelTraffic, metric: Metric): number[] {
  return metric === 'tokens' ? series.daily_tokens : series.daily_requests;
}

/**
 * Bars for one model's days, scaled to its own busiest day. Hover or focus a
 * day for its value; arrow keys move between days.
 */
function DailyBars({
  label,
  dates,
  values,
  metric,
}: {
  label: string;
  dates: string[];
  values: number[];
  metric: Metric;
}) {
  const f = useStatsFormat();
  const { t } = f;
  const appearance = useTheme().resolvedTheme;
  const [active, setActive] = useState<number | null>(null);
  const n = values.length;
  const max = Math.max(...values, 1);
  const peak = values.indexOf(Math.max(...values));
  // Leave air between bars only while there are few enough to see it.
  const gap = n <= 60 ? 0.25 : 0;

  const pick = (event: PointerEvent<SVGSVGElement>) => {
    const box = event.currentTarget.getBoundingClientRect();
    if (box.width <= 0) return;
    const i = Math.floor(((event.clientX - box.left) / box.width) * n);
    setActive(Math.min(n - 1, Math.max(0, i)));
  };
  const step = (event: KeyboardEvent<SVGSVGElement>) => {
    const moves: Record<string, (i: number) => number> = {
      ArrowLeft: (i) => i - 1,
      ArrowRight: (i) => i + 1,
      Home: () => 0,
      End: () => n - 1,
    };
    const move = moves[event.key];
    if (!move) return;
    event.preventDefault();
    setActive((i) => Math.min(n - 1, Math.max(0, move(i ?? n - 1))));
  };

  return (
    <div className="relative h-8">
      <svg
        role="img"
        aria-label={fill(
          metric === 'tokens'
            ? t(
                'stats.models.bars_tokens',
                '{model}, tokens per day. Busiest day {date}: {value} tokens.',
              )
            : t(
                'stats.models.bars_requests',
                '{model}, requests per day. Busiest day {date}: {value} requests.',
              ),
          { model: label, date: f.day(dates[peak] ?? ''), value: f.compact(values[peak] ?? 0) },
        )}
        tabIndex={0}
        viewBox={`0 0 ${n} 100`}
        preserveAspectRatio="none"
        className="block h-full w-full cursor-crosshair rounded-sm focus:outline-none focus-visible:ring-2 focus-visible:ring-gray-400"
        onPointerMove={pick}
        onPointerLeave={() => setActive(null)}
        onFocus={() => setActive((i) => i ?? n - 1)}
        onBlur={() => setActive(null)}
        onKeyDown={step}
      >
        {values.map((v, i) => {
          // Anything served stays visible next to a much busier day.
          const h = v > 0 ? Math.max(3, (v / max) * 100) : 0;
          return (
            <rect
              key={dates[i]}
              x={i + gap / 2}
              y={100 - h}
              width={1 - gap}
              height={h}
              fill={i === active ? BAR_ACTIVE[appearance] : BAR}
              // The first and last days are cut by the window, as in the daily chart.
              fillOpacity={i === 0 || i === n - 1 ? 0.35 : 1}
            />
          );
        })}
      </svg>
      {active !== null && (
        <div
          role="status"
          className="pointer-events-none absolute bottom-full z-10 mb-1 -translate-x-1/2 whitespace-nowrap rounded-md border border-gray-200 bg-white px-2 py-1 text-xs shadow-sm"
          style={{ left: `${((active + 0.5) / n) * 100}%` }}
        >
          <span className="font-semibold tabular-nums text-gray-950">
            {dayValue(f, metric, values[active])}
          </span>{' '}
          <span className="text-gray-500">
            {active === 0 || active === n - 1 ? f.partialDay(dates[active]) : f.day(dates[active])}
          </span>
        </div>
      )}
    </div>
  );
}

/** "1.2K tokens" / "1 request", in the reader's language. */
function dayValue(f: StatsFormat, metric: Metric, value: number): string {
  const { t } = f;
  const one = value === 1;
  const template =
    metric === 'tokens'
      ? one
        ? t('stats.models.value_token_one', '{value} token')
        : t('stats.models.value_token_other', '{value} tokens')
      : one
        ? t('stats.models.value_request_one', '{value} request')
        : t('stats.models.value_request_other', '{value} requests');
  return fill(template, { value: f.compact(value) });
}

function Chevron({ open }: { open: boolean }) {
  return (
    <svg
      aria-hidden="true"
      viewBox="0 0 20 20"
      className={`h-5 w-5 shrink-0 text-gray-500 transition-transform ${open ? 'rotate-90' : ''}`}
    >
      <path d="M7.5 5 12.5 10 7.5 15" fill="none" stroke="currentColor" strokeWidth="2" />
    </svg>
  );
}

/** Requests and tokens per day for each model, folded until the reader opens it. */
export function ModelTrafficSection({
  models,
  dates,
}: {
  models: NonNullable<PublicStats['models']>;
  dates: string[];
}): JSX.Element {
  const f = useStatsFormat();
  const { t } = f;
  const [open, setOpen] = useState(false);
  const [metric, setMetric] = useState<Metric>('tokens');
  const otherLabel = t('stats.models.other', 'Other models');
  const rows: { key: string; label: string; series: ModelTraffic }[] = [
    ...[...models.items]
      .sort((a, b) => b[metric] - a[metric] || a.name.localeCompare(b.name))
      .map((m) => ({ key: m.name, label: m.name, series: m })),
    ...(models.other ? [{ key: '__other__', label: otherLabel, series: models.other }] : []),
  ];
  const all = (m: Metric) => rows.reduce((sum, r) => sum + r.series[m], 0);
  const top = [...models.items].sort((a, b) => b.tokens - a.tokens)[0];

  return (
    <section className="space-y-4" aria-labelledby="stats-models">
      <div className="space-y-1">
        <h2 id="stats-models" className="font-serif text-2xl font-semibold text-gray-900">
          <button
            type="button"
            aria-expanded={open}
            aria-controls="stats-models-body"
            onClick={() => setOpen((o) => !o)}
            className="-ml-1 inline-flex items-center gap-1.5 rounded-md px-1 text-left hover:text-gray-700 focus:outline-none focus-visible:ring-2 focus-visible:ring-gray-400"
          >
            <Chevron open={open} />
            {t('stats.models.title', 'Traffic by model')}
          </button>
        </h2>
        <p className="max-w-3xl text-sm text-gray-600">
          {(() => {
            const intro = fill(
              models.other
                ? t(
                    'stats.models.intro_with_other',
                    'Requests and tokens per day for each of the {count} models we offer, with every other model counted together.',
                  )
                : t(
                    'stats.models.intro',
                    'Requests and tokens per day for each of the {count} models we offer.',
                  ),
              { count: String(models.items.length) },
            );
            if (!top || all('tokens') <= 0) return intro;
            return fill(t('stats.models.intro_and_top', '{intro} {top}'), {
              intro,
              top: fill(t('stats.models.top', '{model} served {share} of all tokens.'), {
                model: top.name,
                share: f.percent(top.tokens / all('tokens')),
              }),
            });
          })()}
        </p>
      </div>
      <div id="stats-models-body" hidden={!open}>
        {open && (
          <div className="min-w-0 rounded-2xl border border-gray-200 bg-white p-5 shadow-sm sm:p-6">
            <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
              <h3 id="stats-models-table" className="text-sm font-semibold text-gray-900">
                {metric === 'tokens'
                  ? t('stats.models.tokens_per_day', 'Tokens per day, by model')
                  : t('stats.models.requests_per_day', 'Requests per day, by model')}
              </h3>
              <div
                className="inline-flex rounded-lg border border-gray-200 p-0.5"
                role="group"
                aria-label={t('stats.measure', 'Measure')}
              >
                {(['tokens', 'requests'] as const).map((m) => (
                  <button
                    key={m}
                    type="button"
                    aria-pressed={metric === m}
                    onClick={() => setMetric(m)}
                    className={`rounded-md px-2.5 py-1 text-xs font-medium ${
                      metric === m ? 'bg-gray-900 text-white' : 'text-gray-600 hover:bg-gray-100'
                    }`}
                  >
                    {m === 'tokens' ? t('stats.tokens', 'Tokens') : t('stats.requests', 'Requests')}
                  </button>
                ))}
              </div>
            </div>
            {/* A table by role, so each row can wrap its bars below it on a phone. */}
            <div role="table" aria-labelledby="stats-models-table" className="text-sm">
              <div role="rowgroup">
                <div
                  role="row"
                  className={`${COLUMNS} border-b border-gray-200 py-2 text-left text-xs uppercase tracking-wide text-gray-500`}
                >
                  <span role="columnheader" className="font-medium">
                    {t('stats.model', 'Model')}
                  </span>
                  <span role="columnheader" className="text-right font-medium">
                    {metric === 'tokens'
                      ? t('stats.tokens', 'Tokens')
                      : t('stats.requests', 'Requests')}
                  </span>
                  <span role="columnheader" className="hidden text-right font-medium sm:block">
                    {t('stats.models.share', 'Share')}
                  </span>
                  {/* On a phone the bars sit below each row, under no heading of
                      their own; a screen reader still hears the column's name. */}
                  <span role="columnheader" className="sr-only font-medium sm:not-sr-only">
                    {t('stats.models.per_day', 'Per day')}
                  </span>
                </div>
              </div>
              <div role="rowgroup">
                {rows.map((r) => (
                  <div
                    key={r.key}
                    role="row"
                    className={`${COLUMNS} gap-y-1.5 border-b border-gray-100 py-2`}
                  >
                    <span
                      role="cell"
                      className={`break-words ${r.key === '__other__' ? 'text-gray-600' : 'font-mono text-[13px] text-gray-900'}`}
                    >
                      {r.label}
                    </span>
                    <span role="cell" className="text-right tabular-nums text-gray-700">
                      {f.compact(r.series[metric])}
                    </span>
                    <span
                      role="cell"
                      className="hidden text-right tabular-nums text-gray-600 sm:block"
                    >
                      {f.percent(all(metric) ? r.series[metric] / all(metric) : 0)}
                    </span>
                    <span role="cell" className="col-span-2 sm:col-span-1">
                      <DailyBars
                        label={r.label}
                        dates={dates}
                        values={daily(r.series, metric)}
                        metric={metric}
                      />
                    </span>
                  </div>
                ))}
              </div>
            </div>
            <p className="mt-3 text-xs text-gray-500">
              {t(
                'stats.models.footnote',
                "Each row is scaled to that model's busiest day. The first and last days are partial and drawn fainter. Hover or focus a row's bars for a day's value.",
              )}
            </p>
          </div>
        )}
      </div>
    </section>
  );
}
