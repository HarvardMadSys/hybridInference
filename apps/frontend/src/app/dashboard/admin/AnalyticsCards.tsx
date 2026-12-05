'use client';

// Loaded via next/dynamic from AnalyticsTab — do not import statically, or the
// recharts bundle lands back in the tab's initial chunk.
import { useEffect, useState } from 'react';
import {
  Bar,
  BarChart,
  Cell,
  LabelList,
  Pie,
  PieChart,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from 'recharts';
import { AdminAnalyticsResponse, AnalyticsPeriod } from '@/lib/api/admin';
import { userAccountLabel } from '@/lib/utils/userLabel';
import { Select } from '@/components/ui/Select';
import { ChartTooltipCard } from './ChartTooltip';

const CHART_COLORS = [
  '#3b82f6',
  '#f59e0b',
  '#10b981',
  '#8b5cf6',
  '#ec4899',
  '#06b6d4',
  '#f97316',
  '#84cc16',
  '#e11d48',
  '#7c3aed',
];
const OTHERS_COLOR = '#9ca3af';

const numberFmt = new Intl.NumberFormat('en-US');

function fmtCount(n: number): string {
  return numberFmt.format(n);
}

function colorFor(name: string, index: number): string {
  if (name === 'others' || name === 'unknown') return OTHERS_COLOR;
  return CHART_COLORS[index % CHART_COLORS.length];
}

function pct(fraction: number): string {
  return `${(fraction * 100).toFixed(1)}%`;
}

/** The Top Users labels take less of a phone's width. */
function useNarrowChart(): boolean {
  const [narrow, setNarrow] = useState(false);
  useEffect(() => {
    if (typeof window.matchMedia !== 'function') return undefined;
    const query = window.matchMedia('(max-width: 639px)');
    const update = () => setNarrow(query.matches);
    update();
    query.addEventListener('change', update);
    return () => query.removeEventListener('change', update);
  }, []);
  return narrow;
}

function fmtBucketTime(iso: string): string {
  if (!iso) return '';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString('en-US', {
    month: 'short',
    day: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
  });
}

function CardTitle({
  children,
  className = '',
}: {
  children: React.ReactNode;
  className?: string;
}) {
  return (
    <p className={`text-xs font-semibold uppercase tracking-wide text-gray-500 ${className}`}>
      {children}
    </p>
  );
}

function ActiveUsersCard({
  data,
  period,
}: {
  data: AdminAnalyticsResponse;
  period: AnalyticsPeriod;
}) {
  const sparklineData = data.sparkline.map((b) => ({
    t: b.start_time,
    v: b.request_count,
  }));
  return (
    <div className="flex flex-col rounded-xl border border-gray-200 bg-white p-5">
      <CardTitle>Active Users</CardTitle>
      <p className="mt-1.5 text-[40px] font-bold leading-none tabular-nums text-gray-900">
        {fmtCount(data.active_users)}
      </p>
      <p className="mt-1.5 text-xs text-gray-500">unique users · past {period}</p>
      <div className="mt-4 h-12">
        <ResponsiveContainer width="100%" height="100%">
          <BarChart data={sparklineData} margin={{ top: 0, right: 0, left: 0, bottom: 0 }}>
            <XAxis dataKey="t" hide />
            <Tooltip
              cursor={{ fill: 'rgba(59,130,246,0.08)' }}
              content={({ active, payload, label }) => {
                if (!active || !payload?.length) return null;
                return (
                  <ChartTooltipCard
                    title={fmtBucketTime(label as string)}
                    rows={[
                      {
                        label: 'Requests',
                        value: fmtCount(payload[0].value as number),
                      },
                    ]}
                  />
                );
              }}
            />
            <Bar dataKey="v" fill="#60a5fa" radius={[2, 2, 0, 0]} isAnimationActive={false} />
          </BarChart>
        </ResponsiveContainer>
      </div>
      <p className="mt-auto pt-4 text-[11px] text-gray-500">total requests over time</p>
    </div>
  );
}

function avgTurns(value: number | null): string {
  return value == null ? '—' : value.toFixed(1);
}

function ConversationDepthCard({
  data,
  period,
}: {
  data: AdminAnalyticsResponse;
  period: AnalyticsPeriod;
}) {
  return (
    <div className="flex flex-col rounded-xl border border-gray-200 bg-white p-5">
      <CardTitle>Avg Conversation Depth</CardTitle>
      <div className="mt-1.5 flex gap-8">
        <div>
          <p className="text-[40px] font-bold leading-none text-gray-900">
            {avgTurns(data.avg_turns)}
          </p>
          <p className="mt-1.5 text-xs text-gray-500">turns / request</p>
        </div>
        <div>
          <p className="text-[40px] font-bold leading-none text-gray-900">
            {avgTurns(data.avg_user_turns)}
          </p>
          <p className="mt-1.5 text-xs text-gray-500">user turns / request</p>
        </div>
      </div>
      <p className="mt-auto pt-4 text-[11px] text-gray-500">
        mean messages per chat request · past {period}
      </p>
    </div>
  );
}

function DonutCard({
  title,
  entries,
}: {
  title: string;
  entries: AdminAnalyticsResponse['by_model'];
}) {
  const data = entries.map((e, i) => ({
    name: e.name,
    value: e.requests,
    fraction: e.fraction,
    color: colorFor(e.name, i),
  }));
  return (
    <div className="rounded-xl border border-gray-200 bg-white p-5">
      <CardTitle className="mb-4">{title}</CardTitle>
      {data.length === 0 ? (
        <p className="text-sm text-gray-500">No data</p>
      ) : (
        <div className="flex items-center gap-5">
          <div className="h-[104px] w-[104px] shrink-0">
            <ResponsiveContainer width="100%" height="100%">
              <PieChart>
                <Pie
                  data={data}
                  cx="50%"
                  cy="50%"
                  innerRadius={32}
                  outerRadius={50}
                  dataKey="value"
                  isAnimationActive={false}
                  stroke="none"
                >
                  {data.map((entry, i) => (
                    <Cell key={i} fill={entry.color} />
                  ))}
                </Pie>
                <Tooltip
                  content={({ active, payload }) => {
                    if (!active || !payload?.length) return null;
                    const point = payload[0].payload as {
                      name: string;
                      value: number;
                      fraction: number;
                    };
                    return (
                      <ChartTooltipCard
                        title={point.name}
                        rows={[
                          {
                            label: 'Requests',
                            value: `${fmtCount(point.value)} · ${pct(point.fraction)}`,
                          },
                        ]}
                      />
                    );
                  }}
                />
              </PieChart>
            </ResponsiveContainer>
          </div>
          <div className="flex min-w-0 flex-1 flex-col gap-2">
            {data.map((entry, i) => (
              <div key={i} className="flex items-center gap-2 text-xs">
                <span
                  className="h-2.5 w-2.5 shrink-0 rounded-sm"
                  style={{ background: entry.color }}
                />
                <span className="min-w-0 flex-1 truncate text-gray-700" title={entry.name}>
                  {entry.name}
                </span>
                <span className="shrink-0 tabular-nums text-gray-500">{fmtCount(entry.value)}</span>
                <span className="w-12 shrink-0 text-right font-medium tabular-nums text-gray-700">
                  {pct(entry.fraction)}
                </span>
              </div>
            ))}
          </div>
        </div>
      )}
    </div>
  );
}

function TopUsersCard({ entries }: { entries: AdminAnalyticsResponse['top_users'] }) {
  const narrow = useNarrowChart();
  const maxLabel = narrow ? 16 : 30;
  const chartData = entries.map((e) => {
    // Named `email` for the chart's data key; an account without one shows
    // its login name (or id) instead.
    const email = userAccountLabel(e);
    return {
      email: email.length > maxLabel ? `${email.slice(0, maxLabel - 2)}…` : email,
      fullEmail: email,
      requests: e.requests,
      pct: parseFloat((e.fraction * 100).toFixed(1)),
    };
  });
  return (
    <div className="rounded-xl border border-gray-200 bg-white p-5 sm:col-span-2">
      <CardTitle className="mb-4">Top Users by Requests</CardTitle>
      {entries.length === 0 ? (
        <p className="text-sm text-gray-500">No data</p>
      ) : (
        <div style={{ height: Math.max(160, entries.length * 30 + 16) }}>
          <ResponsiveContainer width="100%" height="100%">
            <BarChart
              layout="vertical"
              data={chartData}
              margin={{ top: 0, right: narrow ? 40 : 52, left: 0, bottom: 0 }}
              barCategoryGap="20%"
            >
              <XAxis type="number" hide />
              <YAxis
                type="category"
                dataKey="email"
                width={narrow ? 118 : 190}
                tick={{ fontSize: 12, fill: '#4b5563' }}
              />
              <Tooltip
                cursor={{ fill: 'rgba(59,130,246,0.06)' }}
                content={({ active, payload }) => {
                  if (!active || !payload?.length) return null;
                  const point = payload[0].payload as {
                    fullEmail: string;
                    requests: number;
                    pct: number;
                  };
                  return (
                    <ChartTooltipCard
                      title={point.fullEmail}
                      rows={[
                        {
                          label: 'Requests',
                          value: `${fmtCount(point.requests)} · ${point.pct}%`,
                        },
                      ]}
                    />
                  );
                }}
              />
              <Bar dataKey="requests" radius={[0, 3, 3, 0]} isAnimationActive={false}>
                {entries.map((_, i) => (
                  <Cell key={i} fill={CHART_COLORS[i % CHART_COLORS.length]} />
                ))}
                <LabelList
                  dataKey="requests"
                  position="right"
                  fill="#374151"
                  fontSize={11}
                  formatter={(v) => (v == null ? '' : fmtCount(Number(v)))}
                />
              </Bar>
            </BarChart>
          </ResponsiveContainer>
        </div>
      )}
    </div>
  );
}

function TopUsersByModelCard({
  entries,
}: {
  entries: AdminAnalyticsResponse['by_model_top_users'];
}) {
  const models = entries ?? [];
  const [selectedModel, setSelectedModel] = useState('');
  // Fall back to the highest-volume model when the stored selection is absent
  // from the current list (e.g. after switching period) so the select never dangles.
  const active = models.find((m) => m.model === selectedModel) ?? models[0];

  if (!active) {
    return (
      <div className="rounded-xl border border-gray-200 bg-white p-5 sm:col-span-2">
        <CardTitle className="mb-4">Top Users by Model</CardTitle>
        <p className="text-sm text-gray-500">No data</p>
      </div>
    );
  }

  return (
    <div className="rounded-xl border border-gray-200 bg-white p-5 sm:col-span-2">
      <div className="mb-4 flex flex-wrap items-center justify-between gap-3">
        <CardTitle>Top Users by Model</CardTitle>
        <Select
          aria-label="Select model"
          value={active.model}
          onValueChange={setSelectedModel}
          options={models.map((m) => ({ value: m.model, label: m.model }))}
          searchPlaceholder="Search models…"
          className="w-56 max-w-full"
        />
      </div>
      <p className="mb-3 text-[11px] text-gray-500">
        {fmtCount(active.requests)} requests · {fmtCount(active.tokens)} tokens ·{' '}
        {fmtCount(active.prompt_tokens)} input ({fmtCount(active.cache_read_tokens)} cached) ·{' '}
        {fmtCount(active.completion_tokens)} output · signed-in users
      </p>
      <div className="overflow-x-auto">
        <table className="w-full text-sm">
          <thead>
            <tr className="border-b border-gray-200 text-left text-[11px] uppercase tracking-wide text-gray-500">
              <th className="py-2 pr-3 font-semibold">#</th>
              <th className="py-2 pr-3 font-semibold">User</th>
              <th className="py-2 pr-3 text-right font-semibold">Requests</th>
              <th className="py-2 pr-3 text-right font-semibold">Share</th>
              <th
                className="py-2 pr-3 text-right font-semibold"
                title="Prompt tokens, cached ones included"
              >
                Input
              </th>
              <th
                className="py-2 pr-3 text-right font-semibold"
                title="Prefill tokens served from the prompt cache"
              >
                Cached
              </th>
              <th
                className="py-2 pr-3 text-right font-semibold"
                title="Completion tokens, reasoning included"
              >
                Output
              </th>
              <th className="py-2 text-right font-semibold" title="Prefill + output">
                Tokens
              </th>
            </tr>
          </thead>
          <tbody>
            {active.users.map((u, i) => (
              <tr key={u.user_id} className="border-b border-gray-100 last:border-0">
                <td className="py-2 pr-3 tabular-nums text-gray-500">{i + 1}</td>
                <td className="py-2 pr-3 text-gray-700">
                  <span className="block max-w-[280px] truncate" title={userAccountLabel(u)}>
                    {userAccountLabel(u)}
                  </span>
                </td>
                <td className="py-2 pr-3 text-right tabular-nums text-gray-900">
                  {fmtCount(u.requests)}
                </td>
                <td className="py-2 pr-3 text-right tabular-nums text-gray-500">
                  {active.requests > 0 ? pct(u.requests / active.requests) : '—'}
                </td>
                <td className="py-2 pr-3 text-right tabular-nums text-gray-900">
                  {fmtCount(u.prompt_tokens)}
                </td>
                <td className="py-2 pr-3 text-right tabular-nums text-gray-500">
                  {fmtCount(u.cache_read_tokens)}
                </td>
                <td className="py-2 pr-3 text-right tabular-nums text-gray-900">
                  {fmtCount(u.completion_tokens)}
                </td>
                <td className="py-2 text-right tabular-nums text-gray-900">{fmtCount(u.tokens)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}

export default function AnalyticsCards({
  data,
  period,
}: {
  data: AdminAnalyticsResponse;
  period: AnalyticsPeriod;
}) {
  return (
    <>
      <ActiveUsersCard data={data} period={period} />
      <ConversationDepthCard data={data} period={period} />
      <DonutCard title="Requests by Model" entries={data.by_model} />
      <DonutCard title="Requests by Provider" entries={data.by_provider} />
      <TopUsersCard entries={data.top_users} />
      <TopUsersByModelCard entries={data.by_model_top_users} />
    </>
  );
}
