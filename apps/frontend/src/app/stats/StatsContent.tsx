'use client';

import dynamic from 'next/dynamic';
import { useEffect, useState, type ReactNode } from 'react';
import { useBranding } from '@/components/providers/SiteConfigProvider';
import { useTheme } from '@/components/providers/ThemeProvider';
import { getPublicStats, type PublicStats, type PublicStatsResult } from '@/lib/api/publicStats';
import { fill } from '@/lib/utils/interpolate';
import {
  CONTINENTS,
  KIND_COLORS,
  KIND_ORDER,
  LEVEL_STEPS,
  levelStep,
  MAP_ASPECT,
  NO_REQUESTS_FILL,
  type Appearance,
} from './format';
import { ModelTrafficSection } from './ModelTraffic';
import { useStatsFormat } from './useStatsFormat';

const chartLoading = () => <div className="h-[200px] animate-pulse rounded-lg bg-gray-50" />;
const CountryMap = dynamic(() => import('./CountryMap').then((m) => m.CountryMap), {
  ssr: false,
  loading: () => (
    <div className="animate-pulse rounded-lg bg-gray-50" style={{ aspectRatio: MAP_ASPECT }} />
  ),
});
const DailyTokensChart = dynamic(() => import('./StatsCharts').then((m) => m.DailyTokensChart), {
  ssr: false,
  loading: chartLoading,
});
const WeeklyLinesChart = dynamic(() => import('./StatsCharts').then((m) => m.WeeklyLinesChart), {
  ssr: false,
  loading: chartLoading,
});
const KindShareChart = dynamic(() => import('./StatsCharts').then((m) => m.KindShareChart), {
  ssr: false,
  loading: chartLoading,
});

const SECOND_SERIES = '#eb6834';
/** Languages listed until the reader asks for all: as many as the top countries. */
const LANGUAGES_SHOWN = 12;

function Card({ children, className = '' }: { children: ReactNode; className?: string }) {
  return (
    <div
      className={`min-w-0 rounded-2xl border border-gray-200 bg-white p-5 shadow-sm sm:p-6 ${className}`}
    >
      {children}
    </div>
  );
}

interface LegendItem {
  label: string;
  color: string;
  /** A swatch for bars; a short line otherwise. */
  box?: boolean;
  /** A dashed line: the segment to a partial week. */
  dashed?: boolean;
}

function Legend({ items }: { items: LegendItem[] }) {
  return (
    <div className="flex flex-wrap gap-x-4 gap-y-1 text-xs text-gray-600">
      {items.map((item) => (
        <span key={item.label} className="inline-flex items-center gap-1.5">
          {item.dashed ? (
            <svg aria-hidden="true" width="14" height="2" className="shrink-0">
              <line
                x1="0"
                y1="1"
                x2="14"
                y2="1"
                stroke={item.color}
                strokeWidth="2"
                strokeDasharray="4 3"
              />
            </svg>
          ) : (
            <span
              aria-hidden="true"
              className={item.box ? 'h-2.5 w-2.5 rounded-sm' : 'h-0.5 w-3.5 rounded-full'}
              style={{ backgroundColor: item.color }}
            />
          )}
          {item.label}
        </span>
      ))}
    </div>
  );
}

/** The five request levels, as the map and the codes below it are shaded. */
function LevelLegend({ appearance }: { appearance: Appearance }) {
  const { t } = useStatsFormat();
  const swatch = 'h-2.5 w-4 rounded-sm';
  return (
    <div className="flex flex-wrap items-center gap-x-5 gap-y-1 text-xs text-gray-600">
      <span className="inline-flex items-center gap-2">
        <span>{t('stats.countries.fewer', 'Fewer requests')}</span>
        <span className="inline-flex gap-0.5" aria-hidden="true">
          {LEVEL_STEPS[appearance].map((step) => (
            <span key={step.fill} className={swatch} style={{ backgroundColor: step.fill }} />
          ))}
        </span>
        <span>{t('stats.countries.more', 'More requests')}</span>
      </span>
      <span className="inline-flex items-center gap-1.5">
        <span
          aria-hidden="true"
          className={swatch}
          style={{ backgroundColor: NO_REQUESTS_FILL[appearance] }}
        />
        <span>{t('stats.countries.none', 'No requests')}</span>
      </span>
    </div>
  );
}

function BarList({
  id,
  rows,
}: {
  id?: string;
  rows: { key: string; label: ReactNode; value: number; display: string }[];
}) {
  const max = Math.max(...rows.map((r) => r.value), 1);
  return (
    <ul id={id} className="space-y-1.5">
      {rows.map((r) => (
        <li
          key={r.key}
          // A narrower name column on a phone leaves the bars some length.
          className="grid grid-cols-[minmax(0,7.5rem)_minmax(0,1fr)_3rem] items-center gap-3 text-sm sm:grid-cols-[minmax(0,10rem)_minmax(0,1fr)_3.5rem]"
        >
          <span className="truncate text-gray-800">{r.label}</span>
          <span className="h-2.5">
            <span
              className="block h-full rounded-r"
              style={{
                width: `${Math.max(1, (r.value / max) * 100)}%`,
                backgroundColor: KIND_COLORS.coding,
              }}
            />
          </span>
          <span className="text-right text-xs tabular-nums text-gray-600">{r.display}</span>
        </li>
      ))}
    </ul>
  );
}

function Tile({ label, value, note }: { label: string; value: string; note: string }) {
  return (
    <div className="min-w-0 rounded-2xl border border-gray-200 bg-white p-5 shadow-sm">
      <p className="text-sm font-medium text-gray-600">{label}</p>
      <p className="mt-1 text-4xl font-semibold tracking-tight text-gray-950">{value}</p>
      <p className="mt-2 text-sm text-gray-600">{note}</p>
    </div>
  );
}

function SectionHeading({
  id,
  title,
  children,
}: {
  id: string;
  title: string;
  children: ReactNode;
}) {
  return (
    <div className="space-y-1">
      <h2 id={id} className="font-serif text-2xl font-semibold text-gray-900">
        {title}
      </h2>
      <p className="max-w-3xl text-sm text-gray-600">{children}</p>
    </div>
  );
}

/** A method note: its bold lead, then the explanation. */
function Method({ lead, children }: { lead: string; children: ReactNode }) {
  return (
    <p>
      <span className="font-semibold text-gray-900">{lead}</span> {children}
    </p>
  );
}

/** The tiles and first chart's place while the snapshot loads, so the page does not jump. */
function StatsSkeleton() {
  const block = 'animate-pulse rounded-2xl border border-gray-200 bg-white shadow-sm';
  return (
    <div aria-hidden="true" className="space-y-4">
      <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
        {[0, 1, 2, 3].map((i) => (
          <div key={i} className={`h-[8.5rem] ${block}`} />
        ))}
      </div>
      <div className={`h-80 ${block}`} />
    </div>
  );
}

function StatsBody({ stats }: { stats: PublicStats }) {
  const f = useStatsFormat();
  const { t } = f;
  const appearance = useTheme().resolvedTheme;
  const [metric, setMetric] = useState<'tokens' | 'requests'>('tokens');
  const [allLanguages, setAllLanguages] = useState(false);
  const { totals, registrations, models, countries, languages, agents, thresholds } = stats;
  const lastPartial = stats.last_week_partial;
  // Locations reach back only as far as the country data is kept; say so when
  // that is later than the window's first day.
  const countriesSince =
    countries.since && countries.since > stats.window.start.slice(0, 10) ? countries.since : null;
  // The weekly lines dash the way to a partial week; their legends say so.
  const partialWeek: LegendItem[] =
    stats.first_week_partial || lastPartial
      ? [{ label: t('stats.partial_week', 'Partial week'), color: '#9ca3af', dashed: true }]
      : [];
  const withheld = fill(t('stats.withheld', 'fewer than {count}'), {
    count: String(thresholds.min_public_accounts),
  });
  const continents = Object.keys(CONTINENTS)
    .map((code) => ({
      code,
      name: f.continent(code),
      rows: countries.all.filter((c) => c.continent === code),
    }))
    .filter((c) => c.rows.length > 0);
  const agentProducts = agents.products.filter((p) => p.kind === 'coding' || p.kind === 'general');
  const chatApps = agents.products.filter((p) => p.kind === 'chat');
  // The tiles count everything recorded; the charts cover the window. A snapshot
  // made before all-time totals existed has only the window's.
  const allTime = stats.all_time;
  const tile = allTime ?? { ...totals, countries, languages, agents };

  return (
    <div className="space-y-12">
      <div className="space-y-3">
        {allTime && (
          <p className="text-sm text-gray-500">
            {fill(
              t(
                'stats.tiles.since',
                'Totals since {since}. The charts below cover the last {days} days.',
              ),
              { since: f.date(allTime.since), days: String(stats.window.days) },
            )}
          </p>
        )}
        <div
          className={`grid gap-4 sm:grid-cols-2 ${registrations ? 'lg:grid-cols-3' : 'lg:grid-cols-4'}`}
        >
          <Tile
            label={t('stats.tile.tokens', 'Tokens served')}
            value={f.compact(tile.tokens)}
            note={fill(
              t('stats.tile.tokens_note', '{requests} requests from {accounts} accounts'),
              {
                requests: f.compact(tile.requests),
                accounts: f.whole(tile.accounts),
              },
            )}
          />
          {registrations && (
            <>
              <Tile
                label={t('stats.tile.approved', 'Approved users')}
                value={f.whole(registrations.approved)}
                note={t('stats.tile.approved_note', 'Accounts with access to the API')}
              />
              <Tile
                label={t('stats.tile.waiting', 'Waiting list')}
                value={f.whole(registrations.waiting)}
                note={
                  registrations.waiting > 0
                    ? t('stats.tile.waiting_note', 'Sign-ups waiting for review')
                    : t('stats.tile.waiting_none', 'No sign-ups are waiting for review')
                }
              />
            </>
          )}
          <Tile
            label={t('stats.tile.countries', 'Countries & territories')}
            value={f.whole(tile.countries.total)}
            note={fill(
              t(
                'stats.tile.countries_note',
                '{count} with {min}+ requests, on {continents} continents',
              ),
              {
                count: String(tile.countries.total_min_requests),
                min: String(thresholds.min_country_requests),
                continents: String(tile.countries.continents),
              },
            )}
          />
          <Tile
            label={t('stats.tile.languages', 'Languages')}
            value={tile.languages ? f.whole(tile.languages.total) : '—'}
            note={
              tile.languages
                ? fill(
                    t(
                      'stats.tile.languages_note',
                      '{count} of {classified} classified accounts also write in a language other than English',
                    ),
                    {
                      count: f.whole(tile.languages.accounts_non_english),
                      classified: f.whole(tile.languages.accounts_classified),
                    },
                  )
                : t('stats.tile.languages_none', 'Not measured on this deployment')
            }
          />
          <Tile
            label={t('stats.tile.agents', 'Agent clients')}
            value={f.whole(tile.agents.clients_total)}
            note={fill(
              t(
                'stats.tile.agents_note',
                '{multi} used by more than one account; {products} known agent products',
              ),
              {
                multi: String(tile.agents.clients_multi_account),
                products: String(tile.agents.products_total),
              },
            )}
          />
        </div>
      </div>

      <section className="space-y-4" aria-labelledby="stats-tokens">
        <SectionHeading id="stats-tokens" title={t('stats.tile.tokens', 'Tokens served')}>
          {fill(
            t(
              'stats.tokens.intro',
              '{tokens} tokens over {days} days: {input} input and {output} output. Agents resend their whole conversation on every turn, so input dominates, and at least {cached} of it was served from the prompt cache.',
            ),
            {
              tokens: f.compact(totals.tokens),
              days: String(stats.window.days),
              input: f.compact(totals.input_tokens),
              output: f.compact(totals.output_tokens),
              cached: f.percent(totals.cached_input_share),
            },
          )}
        </SectionHeading>
        <Card>
          <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
            <h3 className="text-sm font-semibold text-gray-900">
              {metric === 'tokens'
                ? t('stats.tokens_per_day', 'Tokens per day')
                : t('stats.requests_per_day', 'Requests per day')}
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
          <DailyTokensChart daily={stats.daily} metric={metric} />
          <p className="mt-2 text-xs text-gray-500">
            {t('stats.partial_note', 'The first and last days are partial and drawn fainter.')}
          </p>
        </Card>
      </section>

      {models && <ModelTrafficSection models={models} dates={stats.daily.map((d) => d.date)} />}

      <section className="space-y-4" aria-labelledby="stats-countries">
        <SectionHeading
          id="stats-countries"
          title={t('stats.countries.title', 'Countries and territories')}
        >
          {(() => {
            const intro = fill(
              t(
                'stats.countries.intro',
                'Requests came from {count} countries and territories on {continents} continents.',
              ),
              { count: String(countries.total), continents: String(countries.continents) },
            );
            if (!countriesSince) return intro;
            // Joined in the catalog, as Chinese sentences take no space between them.
            return fill(t('stats.countries.intro_and_since', '{intro} {since}'), {
              intro,
              since: fill(t('stats.countries.since', 'Country counts start on {date}.'), {
                date: f.date(countriesSince),
              }),
            });
          })()}
        </SectionHeading>
        <div className="grid items-start gap-4 lg:grid-cols-2">
          <Card>
            <h3 className="text-sm font-semibold text-gray-900">
              {t('stats.active_per_week', 'Active per week')}
            </h3>
            <div className="mb-2 mt-1">
              <Legend
                items={[
                  { label: t('stats.countries.any', 'Any traffic'), color: KIND_COLORS.coding },
                  {
                    label: fill(t('stats.countries.min_week', '{min}+ requests that week'), {
                      min: String(thresholds.min_country_requests),
                    }),
                    color: SECOND_SERIES,
                  },
                  ...partialWeek,
                ]}
              />
            </div>
            <WeeklyLinesChart
              weeks={stats.weeks}
              firstPartial={stats.first_week_partial}
              lastPartial={lastPartial}
              series={[
                {
                  key: 'any',
                  name: t('stats.countries.any', 'Any traffic'),
                  color: KIND_COLORS.coding,
                  values: countries.weekly.map((w) => w.any),
                },
                {
                  key: 'min',
                  name: fill(t('stats.countries.min', '{min}+ requests'), {
                    min: String(thresholds.min_country_requests),
                  }),
                  color: SECOND_SERIES,
                  values: countries.weekly.map((w) => w.min_requests),
                },
              ]}
            />
          </Card>
          <Card>
            <h3 className="mb-3 text-sm font-semibold text-gray-900">
              {fill(t('stats.countries.top', 'Share of requests, top {count}'), {
                count: String(countries.top.length),
              })}
            </h3>
            <BarList
              rows={countries.top.map((c) => ({
                key: c.code,
                label: f.country(c.code, c.alpha2),
                value: c.share,
                display: f.percent(c.share),
              }))}
            />
          </Card>
        </div>
        <Card>
          <h3 className="mb-3 text-sm font-semibold text-gray-900">
            {t('stats.countries.all', 'Every country and territory seen')}
          </h3>
          <CountryMap countries={countries} />
          <div className="mb-5 mt-3">
            <LevelLegend appearance={appearance} />
          </div>
          <dl className="space-y-3">
            {continents.map((c) => (
              <div key={c.code} className="grid gap-2 text-sm sm:grid-cols-[9rem_minmax(0,1fr)]">
                <dt className="text-gray-600">
                  <span className="font-semibold text-gray-900">{c.rows.length}</span> {c.name}
                </dt>
                <dd className="flex flex-wrap gap-1">
                  {c.rows.map((row) => {
                    const name = f.country(row.code, row.alpha2);
                    const step = levelStep(row.level, appearance);
                    return (
                      <span
                        key={row.code}
                        title={name}
                        className="rounded px-1.5 py-0.5 font-mono text-[11px]"
                        style={{ backgroundColor: step.fill, color: step.ink }}
                      >
                        {/* The code for the eye, the name for a screen reader. */}
                        <span aria-hidden="true">{row.code}</span>
                        <span className="sr-only">{name}</span>
                      </span>
                    );
                  })}
                </dd>
              </div>
            ))}
          </dl>
          <p className="mt-3 text-xs text-gray-500">
            {t(
              'stats.countries.legend',
              'Hover or tap a country on the map, or hover a code, for its name.',
            )}
          </p>
        </Card>
      </section>

      {languages && (
        <section className="space-y-4" aria-labelledby="stats-languages">
          <SectionHeading
            id="stats-languages"
            title={t('stats.languages.title', 'Languages people write in')}
          >
            {fill(
              t(
                'stats.languages.intro',
                'We detected {count} languages in the messages people send. English comes first, but {non_english} of the {classified} accounts we could classify also wrote in another language. The count comes from a sample of {sampled} messages, so it is a lower bound.',
              ),
              {
                count: String(languages.total),
                non_english: f.whole(languages.accounts_non_english),
                classified: f.whole(languages.accounts_classified),
                sampled: f.whole(languages.messages_sampled),
              },
            )}
          </SectionHeading>
          <div className="grid items-start gap-4 lg:grid-cols-2">
            <Card>
              <h3 className="text-sm font-semibold text-gray-900">
                {t('stats.languages.weekly', 'Languages detected per week')}
              </h3>
              <div className="mb-2 mt-1 min-h-4">
                <Legend items={partialWeek} />
              </div>
              <WeeklyLinesChart
                weeks={stats.weeks}
                firstPartial={stats.first_week_partial}
                lastPartial={lastPartial}
                series={[
                  {
                    key: 'languages',
                    name: t('stats.tile.languages', 'Languages'),
                    color: KIND_COLORS.coding,
                    values: languages.weekly,
                  },
                ]}
              />
            </Card>
            <Card>
              <h3 className="mb-3 text-sm font-semibold text-gray-900">
                {t('stats.languages.accounts', 'Accounts writing in each language')}
              </h3>
              <BarList
                id="stats-languages-list"
                rows={(allLanguages
                  ? languages.items
                  : languages.items.slice(0, LANGUAGES_SHOWN)
                ).map((item) => {
                  const { name, native } = f.language(item.code);
                  return {
                    key: item.code,
                    label: (
                      <>
                        {name}
                        {native && <span className="ml-2 text-gray-500">{native}</span>}
                      </>
                    ),
                    value: item.accounts ?? 1,
                    display:
                      item.accounts === null
                        ? `<${thresholds.min_public_accounts}`
                        : f.whole(item.accounts),
                  };
                })}
              />
              {languages.items.length > LANGUAGES_SHOWN && (
                <button
                  type="button"
                  aria-expanded={allLanguages}
                  aria-controls="stats-languages-list"
                  onClick={() => setAllLanguages((shown) => !shown)}
                  className="mt-3 rounded text-xs font-medium text-gray-600 hover:text-gray-900 hover:underline focus:outline-none focus-visible:ring-2 focus-visible:ring-gray-400"
                >
                  {allLanguages
                    ? fill(t('stats.languages.show_top', 'Show the top {count}'), {
                        count: String(LANGUAGES_SHOWN),
                      })
                    : fill(t('stats.languages.show_all', 'Show all {count} languages'), {
                        count: String(languages.items.length),
                      })}
                </button>
              )}
            </Card>
          </div>
        </section>
      )}

      <section className="space-y-4" aria-labelledby="stats-agents">
        <SectionHeading id="stats-agents" title={t('stats.agents.title', 'Agents calling the API')}>
          {fill(
            t(
              'stats.agents.intro',
              'Requests named {clients} distinct clients in their User-Agent header, counting each name once across versions and platforms. Matching those names and system prompts against known tools gives {products} agent products.',
            ),
            { clients: f.whole(agents.clients_total), products: String(agents.products_total) },
          )}
        </SectionHeading>
        <div className="grid items-start gap-4 lg:grid-cols-2">
          <Card>
            <h3 className="text-sm font-semibold text-gray-900">
              {t('stats.active_per_week', 'Active per week')}
            </h3>
            <div className="mb-2 mt-1">
              <Legend
                items={[
                  { label: t('stats.agents.all', 'All agents'), color: KIND_COLORS.coding },
                  { label: t('stats.agents.known', 'Known agent products'), color: SECOND_SERIES },
                  ...partialWeek,
                ]}
              />
            </div>
            <WeeklyLinesChart
              weeks={stats.weeks}
              firstPartial={stats.first_week_partial}
              lastPartial={lastPartial}
              series={[
                {
                  key: 'clients',
                  name: t('stats.agents.all', 'All agents'),
                  color: KIND_COLORS.coding,
                  values: agents.weekly.map((w) => w.clients),
                },
                {
                  key: 'products',
                  name: t('stats.agents.products', 'Agent products'),
                  color: SECOND_SERIES,
                  values: agents.weekly.map((w) => w.products),
                },
              ]}
            />
          </Card>
          <Card>
            <h3 className="text-sm font-semibold text-gray-900">
              {t('stats.agents.share', 'Share of tokens by kind of client')}
            </h3>
            <div className="mb-2 mt-1">
              <Legend
                items={KIND_ORDER.map((kind) => {
                  const share = agents.kinds.find((k) => k.kind === kind)?.token_share ?? 0;
                  return {
                    label: `${f.kind(kind)} ${f.percent(share)}`,
                    color: KIND_COLORS[kind],
                    box: true,
                  };
                })}
              />
            </div>
            <KindShareChart
              weeks={stats.weeks}
              kindWeekly={agents.kind_weekly}
              firstPartial={stats.first_week_partial}
              lastPartial={lastPartial}
            />
          </Card>
        </div>
        <Card>
          <h3 className="mb-3 text-sm font-semibold text-gray-900">
            {t('stats.agents.products', 'Agent products')}
          </h3>
          <div className="overflow-x-auto">
            <table className="w-full text-sm">
              <thead>
                <tr className="border-b border-gray-200 text-left text-xs uppercase tracking-wide text-gray-500">
                  <th className="py-2 pr-4 font-medium">{t('stats.agents.col_agent', 'Agent')}</th>
                  <th className="hidden py-2 pr-4 font-medium sm:table-cell">
                    {t('stats.agents.col_kind', 'Kind')}
                  </th>
                  <th className="py-2 pr-4 text-right font-medium">
                    {t('stats.tokens', 'Tokens')}
                  </th>
                  <th className="py-2 text-right font-medium">
                    {t('stats.agents.col_accounts', 'Accounts')}
                  </th>
                </tr>
              </thead>
              <tbody>
                {agentProducts.map((p) => {
                  const kind =
                    p.kind === 'coding'
                      ? t('stats.agents.kind_coding', 'Coding')
                      : t('stats.agents.kind_general', 'General-purpose');
                  const swatch = (
                    <span
                      aria-hidden="true"
                      className="h-2.5 w-2.5 shrink-0 rounded-sm"
                      style={{ backgroundColor: KIND_COLORS[p.kind] }}
                    />
                  );
                  return (
                    <tr key={p.name} className="border-b border-gray-100">
                      <td className="py-2 pr-4 text-gray-900">
                        {/* On a phone the kind column folds into the name: its
                            swatch, and its word for a screen reader. */}
                        <span className="inline-flex items-center gap-1.5">
                          <span className="inline-flex sm:hidden">{swatch}</span>
                          {p.name}
                          <span className="sr-only sm:hidden">{`, ${kind}`}</span>
                        </span>
                      </td>
                      <td className="hidden py-2 pr-4 text-gray-600 sm:table-cell">
                        <span className="inline-flex items-center gap-1.5">
                          {swatch}
                          {kind}
                        </span>
                      </td>
                      <td className="whitespace-nowrap py-2 pr-4 text-right tabular-nums text-gray-700">
                        {f.compact(p.tokens)}
                      </td>
                      <td className="whitespace-nowrap py-2 text-right tabular-nums text-gray-700">
                        {p.accounts === null
                          ? `<${thresholds.min_public_accounts}`
                          : f.whole(p.accounts)}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
          {chatApps.length > 0 && (
            <p className="mt-3 text-sm text-gray-600">
              {fill(
                chatApps.length === 1
                  ? t('stats.agents.also_seen_one', 'Also seen: {count} chat app ({names}).')
                  : t('stats.agents.also_seen_other', 'Also seen: {count} chat apps ({names}).'),
                { count: String(chatApps.length), names: chatApps.map((p) => p.name).join(', ') },
              )}
            </p>
          )}
        </Card>
      </section>

      <section className="space-y-4" aria-labelledby="stats-method">
        <h2 id="stats-method" className="font-serif text-2xl font-semibold text-gray-900">
          {t('stats.method.title', 'How these numbers are counted')}
        </h2>
        <div className="grid gap-6 text-sm text-gray-600 md:grid-cols-2">
          {registrations && (
            <Method lead={t('stats.method.accounts', 'Accounts.')}>
              {t(
                'stats.method.accounts_body',
                'Approved users are accounts that have been let in; the waiting list is sign-ups still waiting for review. Both are counted when the snapshot is made.',
              )}
            </Method>
          )}
          <Method lead={t('stats.method.tokens', 'Tokens.')}>
            {t(
              'stats.method.tokens_body',
              'Successful requests only, excluding our own health checks. Input counts the whole prompt, including cached prefixes. Weeks start on Monday (UTC).',
            )}
          </Method>
          {models && (
            <Method lead={t('stats.method.models', 'Models.')}>
              {fill(
                t(
                  'stats.method.models_body',
                  'Each request counts under the model it named, so an alias counts as its model and an auto model as itself, not the model chosen to serve it. Models not offered to the public, and models since retired, are counted together as “{other}”.',
                ),
                { other: t('stats.models.other', 'Other models') },
              )}
            </Method>
          )}
          <Method lead={t('stats.method.countries', 'Countries.')}>
            {t(
              'stats.method.countries_body',
              "Each request's IP address is geolocated when it is logged; only the country is kept. Addresses that cannot be placed are left out.",
            )}
          </Method>
          {languages && (
            <Method lead={t('stats.method.languages', 'Languages.')}>
              {t(
                'stats.method.languages_body',
                "Each week we sample up to 8 distinct messages per account, strip code and markup, and identify the language of each sentence with fastText's lid.176 model. A language counts for an account when at least two sampled messages are mainly in it. Romanized writing, such as Hindi in Latin script, cannot be detected.",
              )}
            </Method>
          )}
          <Method lead={t('stats.method.agents', 'Agents.')}>
            {fill(
              t(
                'stats.method.agents_body',
                'A client is the product name at the start of the User-Agent header, ignoring version and platform; generic HTTP libraries, SDKs and browsers are not counted. A client or product needs {min_requests} successful requests to count. Account counts below {min_accounts} are shown as “{withheld}”.',
              ),
              {
                min_requests: String(thresholds.min_client_requests),
                min_accounts: String(thresholds.min_public_accounts),
                withheld,
              },
            )}
          </Method>
        </div>
      </section>
    </div>
  );
}

export function StatsContent(): JSX.Element {
  const branding = useBranding();
  const f = useStatsFormat();
  const { t } = f;
  const [result, setResult] = useState<PublicStatsResult | null>(null);

  useEffect(() => {
    let active = true;
    getPublicStats().then((r) => {
      if (active) setResult(r);
    });
    return () => {
      active = false;
    };
  }, []);

  const stats = result?.status === 'ok' ? result.stats : null;

  return (
    <div className="space-y-8">
      <header className="space-y-2">
        <h1 className="text-3xl font-bold tracking-tight text-gray-950">
          {fill(t('stats.title', '{app_name} usage stats'), { app_name: branding.appName })}
        </h1>
        <p className="max-w-3xl text-gray-600">
          {stats
            ? t(
                'stats.subtitle',
                'Who has access, how much we serve, where requests come from, which languages people write in, and which agents send them. Aggregates only, refreshed daily.',
              )
            : result?.status === 'unavailable'
              ? t('stats.unavailable', 'Usage stats are not published for this site yet.')
              : result?.status === 'error'
                ? t('stats.error', 'Usage stats could not be loaded. Try again in a few minutes.')
                : t('stats.loading', 'Loading usage stats…')}
        </p>
        {stats && (
          <p className="text-sm text-gray-500">
            {fill(t('stats.window', '{start} – {end} · {days} days · updated {updated}'), {
              start: f.date(stats.window.start),
              end: f.date(stats.window.end),
              days: String(stats.window.days),
              updated: f.date(stats.generated_at),
            })}
          </p>
        )}
      </header>

      {stats ? <StatsBody stats={stats} /> : result === null && <StatsSkeleton />}
    </div>
  );
}
