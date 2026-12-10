'use client';

// Loaded via next/dynamic from StatsContent. Do not import statically, or the
// recharts bundle lands back in the page's initial chunk.
import {
  Bar,
  BarChart,
  CartesianGrid,
  Cell,
  Line,
  LineChart,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from 'recharts';
import type { ClientKind, PublicStats } from '@/lib/api/publicStats';
import { fill } from '@/lib/utils/interpolate';
import { CARD_SURFACE, KIND_COLORS, KIND_ORDER } from './format';
import { useStatsFormat } from './useStatsFormat';

const AXIS_TICK = { fontSize: 11, fill: '#9ca3af' };
const GRID = '#f3f4f6';
// The console's dark border in dark mode; the grid and ticks follow it already.
const AXIS_LINE = { stroke: 'var(--console-border, #e5e7eb)' };
const TOOLTIP_STYLE = {
  borderRadius: 8,
  border: '1px solid #e5e7eb',
  fontSize: 12,
  boxShadow: '0 4px 12px rgba(0,0,0,0.08)',
};

export function DailyTokensChart({
  daily,
  metric,
}: {
  daily: PublicStats['daily'];
  metric: 'tokens' | 'requests';
}): JSX.Element {
  const f = useStatsFormat();
  const { t } = f;
  const data = daily.map((d, i) => ({
    ...d,
    tokens: d.input_tokens + d.output_tokens,
    partial: i === 0 || i === daily.length - 1,
  }));
  return (
    <div className="h-[240px]">
      <ResponsiveContainer width="100%" height="100%">
        <BarChart data={data} margin={{ top: 4, right: 4, left: 0, bottom: 0 }}>
          <CartesianGrid stroke={GRID} vertical={false} />
          <XAxis
            dataKey="date"
            tickFormatter={(v) => f.day(v as string)}
            tick={AXIS_TICK}
            tickLine={false}
            axisLine={AXIS_LINE}
            minTickGap={36}
          />
          <YAxis
            tick={AXIS_TICK}
            tickLine={false}
            axisLine={false}
            width={44}
            tickFormatter={(v) => f.compact(v as number)}
          />
          <Tooltip
            cursor={{ fill: 'rgba(42,120,214,0.06)' }}
            contentStyle={TOOLTIP_STYLE}
            labelFormatter={(label, payload) =>
              payload?.[0]?.payload?.partial
                ? f.partialDay(label as string)
                : f.day(label as string)
            }
            formatter={(_value, _name, item) => {
              const d = item.payload as (typeof data)[number];
              return metric === 'tokens'
                ? [
                    fill(t('stats.tooltip_tokens', '{total} ({input} in, {output} out)'), {
                      total: f.compact(d.tokens),
                      input: f.compact(d.input_tokens),
                      output: f.compact(d.output_tokens),
                    }),
                    t('stats.tokens', 'Tokens'),
                  ]
                : [f.compact(d.requests), t('stats.requests', 'Requests')];
            }}
          />
          <Bar dataKey={metric} radius={[3, 3, 0, 0]} isAnimationActive={false} maxBarSize={24}>
            {data.map((d) => (
              // The first and last days are cut by the window; dim them so a
              // short bar does not read as a real drop.
              <Cell key={d.date} fill={KIND_COLORS.coding} fillOpacity={d.partial ? 0.35 : 1} />
            ))}
          </Bar>
        </BarChart>
      </ResponsiveContainer>
    </div>
  );
}

interface WeeklySeries {
  key: string;
  name: string;
  color: string;
  values: number[];
}

/** The two ends a partial week can sit at, each drawn as its own dashed line. */
const ENDS = ['head', 'tail'] as const;

/**
 * Lines of weekly counts. A partial first or last week would read as a dip,
 * so the segment to it is dashed and its marker hollow, as the legend says; the
 * tooltip names the week partial too.
 */
export function WeeklyLinesChart({
  weeks,
  series,
  firstPartial,
  lastPartial,
}: {
  weeks: string[];
  series: WeeklySeries[];
  firstPartial: boolean;
  lastPartial: boolean;
}): JSX.Element {
  const n = weeks.length;
  const partial = (i: number) => (firstPartial && i === 0) || (lastPartial && i === n - 1);
  // Which weeks each dashed end joins: the partial week and its neighbour.
  const ends = { head: firstPartial ? [0, 1] : [], tail: lastPartial ? [n - 2, n - 1] : [] };
  const data = weeks.map((week, i) => {
    const row: Record<string, string | number | null> = { week };
    for (const s of series) {
      const value = s.values[i] ?? null;
      row[s.key] = partial(i) ? null : value;
      for (const end of ENDS) row[`${s.key}__${end}`] = ends[end].includes(i) ? value : null;
    }
    return row;
  });
  const f = useStatsFormat();
  const label = (week: string) => f.week(week, weeks, firstPartial, lastPartial);
  return (
    <div className="h-[200px]">
      <ResponsiveContainer width="100%" height="100%">
        <LineChart data={data} margin={{ top: 8, right: 12, left: 0, bottom: 0 }}>
          <CartesianGrid stroke={GRID} vertical={false} />
          <XAxis
            dataKey="week"
            tickFormatter={(v) => f.day(v as string)}
            tick={AXIS_TICK}
            tickLine={false}
            axisLine={AXIS_LINE}
            minTickGap={28}
          />
          <YAxis
            tick={AXIS_TICK}
            tickLine={false}
            axisLine={false}
            width={36}
            allowDecimals={false}
            domain={[0, 'auto']}
          />
          <Tooltip
            contentStyle={TOOLTIP_STYLE}
            labelFormatter={(w) => label(w as string)}
            // A series' solid and dashed lines share its name: one row each.
            payloadUniqBy={(entry) => entry.name}
          />
          {series.flatMap((s) => [
            <Line
              key={s.key}
              type="monotone"
              dataKey={s.key}
              name={s.name}
              stroke={s.color}
              strokeWidth={2}
              dot={{ r: 4, fill: s.color, stroke: CARD_SURFACE, strokeWidth: 2 }}
              activeDot={{ r: 5, fill: s.color, stroke: CARD_SURFACE, strokeWidth: 2 }}
              isAnimationActive={false}
            />,
            ...ENDS.filter((end) => ends[end].length > 0).map((end) => (
              <Line
                key={`${s.key}__${end}`}
                type="monotone"
                dataKey={`${s.key}__${end}`}
                name={s.name}
                stroke={s.color}
                strokeWidth={2}
                strokeDasharray="4 3"
                // Only the partial week's own marker: its neighbour has the solid one.
                dot={({ cx, cy, index }) =>
                  partial(index) && cx != null && cy != null ? (
                    <circle
                      key={`${s.key}__${end}-${index}`}
                      cx={cx}
                      cy={cy}
                      r={3.5}
                      fill={CARD_SURFACE}
                      stroke={s.color}
                      strokeWidth={2}
                    />
                  ) : null
                }
                activeDot={false}
                isAnimationActive={false}
              />
            )),
          ])}
        </LineChart>
      </ResponsiveContainer>
    </div>
  );
}

export function KindShareChart({
  weeks,
  kindWeekly,
  firstPartial,
  lastPartial,
}: {
  weeks: string[];
  kindWeekly: Record<ClientKind, number>[];
  firstPartial: boolean;
  lastPartial: boolean;
}): JSX.Element {
  const f = useStatsFormat();
  const data = weeks.map((week, i) => ({ week, ...kindWeekly[i] }));
  return (
    <div className="h-[200px]">
      <ResponsiveContainer width="100%" height="100%">
        <BarChart data={data} margin={{ top: 4, right: 4, left: 0, bottom: 0 }}>
          <CartesianGrid stroke={GRID} vertical={false} />
          <XAxis
            dataKey="week"
            tickFormatter={(v) => f.day(v as string)}
            tick={AXIS_TICK}
            tickLine={false}
            axisLine={AXIS_LINE}
            minTickGap={28}
          />
          <YAxis
            tick={AXIS_TICK}
            tickLine={false}
            axisLine={false}
            width={40}
            domain={[0, 1]}
            ticks={[0, 0.25, 0.5, 0.75, 1]}
            tickFormatter={(v) => `${Math.round((v as number) * 100)}%`}
          />
          <Tooltip
            contentStyle={TOOLTIP_STYLE}
            cursor={{ fill: 'rgba(0,0,0,0.03)' }}
            labelFormatter={(w) => f.week(w as string, weeks, firstPartial, lastPartial)}
            formatter={(value, name) => [f.percent(value as number), name as string]}
          />
          {KIND_ORDER.map((kind) => (
            <Bar
              key={kind}
              dataKey={kind}
              name={f.kind(kind)}
              stackId="share"
              fill={KIND_COLORS[kind]}
              // A 2px gap of the card between segments, in either theme.
              stroke={CARD_SURFACE}
              strokeWidth={2}
              maxBarSize={28}
              isAnimationActive={false}
            />
          ))}
        </BarChart>
      </ResponsiveContainer>
    </div>
  );
}
