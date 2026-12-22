'use client';

import { useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import {
  Bar,
  BarChart,
  CartesianGrid,
  Legend,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from 'recharts';

import type { DecisionsRange } from '@/lib/api/admin';
import { getNimbusDecisions } from '@/lib/api/nimbus';
import { getErrorMessage } from '@/lib/utils/errors';
import {
  AXIS_TICK,
  DecisionRangeButtons,
  fillDecisionBuckets,
  fmtBucketLabel,
  GRID_STROKE,
  LEGEND_STYLE,
  RANGE_WINDOW_SECONDS,
  TOOLTIP_STYLE,
  xTickInterval,
} from './DecisionTimeline';

export function NimbusDecisionsPanel({ modelId }: { modelId: string }) {
  const [range, setRange] = useState<DecisionsRange>('24h');
  const { data, error, isPending, dataUpdatedAt } = useQuery({
    queryKey: ['admin', 'nimbus', 'decisions', modelId, range],
    queryFn: () => getNimbusDecisions(modelId, range),
    retry: false,
    refetchOnWindowFocus: false,
  });

  const total = data ? data.local + data.remote : 0;
  const buckets =
    data && total
      ? fillDecisionBuckets(
          data.buckets,
          data.bucket_seconds,
          RANGE_WINDOW_SECONDS[range],
          dataUpdatedAt,
          (bucket_start) => ({ bucket_start, local: 0, remote: 0 }),
        )
      : [];

  return (
    <section aria-label="Nimbus decisions" className="bg-white p-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="text-[12px] tabular-nums text-gray-700">
          {data && total > 0 && !error && (
            <>
              {total.toLocaleString()} requests · {((100 * data.local) / total).toFixed(1)}% Local ·{' '}
              {((100 * data.remote) / total).toFixed(1)}% Remote
            </>
          )}
        </span>
        <DecisionRangeButtons range={range} onChange={setRange} />
      </div>
      {error ? (
        <div role="alert" className="mt-3 rounded-lg bg-red-50 px-3 py-2 text-[12px] text-red-700">
          {getErrorMessage(error)}
        </div>
      ) : isPending || !total ? (
        <div
          role="status"
          className="mt-2 rounded-lg border border-dashed border-gray-200 py-8 text-center text-[12px] text-gray-500"
        >
          {isPending ? 'Loading...' : 'No Nimbus decisions in this window.'}
        </div>
      ) : (
        <div className="mt-2 h-[210px] w-full">
          <ResponsiveContainer width="100%" height="100%">
            <BarChart data={buckets} margin={{ top: 8, right: 12, bottom: 4, left: 0 }}>
              <CartesianGrid stroke={GRID_STROKE} strokeDasharray="3 3" />
              <XAxis
                dataKey="bucket_start"
                tickFormatter={(iso) => fmtBucketLabel(iso, range)}
                interval={xTickInterval(buckets.length)}
                tickLine={false}
                tick={AXIS_TICK}
              />
              <YAxis allowDecimals={false} width={42} tickLine={false} tick={AXIS_TICK} />
              <Tooltip
                labelFormatter={(iso) => new Date(String(iso)).toLocaleString()}
                cursor={{ fill: 'rgba(0,0,0,0.04)' }}
                contentStyle={TOOLTIP_STYLE}
              />
              <Legend wrapperStyle={LEGEND_STYLE} iconSize={10} />
              <Bar
                dataKey="local"
                stackId="destination"
                name="Local"
                fill="#adbcd1"
                maxBarSize={28}
                isAnimationActive={false}
              />
              <Bar
                dataKey="remote"
                stackId="destination"
                name="Remote"
                fill="#2563eb"
                maxBarSize={28}
                isAnimationActive={false}
              />
            </BarChart>
          </ResponsiveContainer>
        </div>
      )}
    </section>
  );
}
