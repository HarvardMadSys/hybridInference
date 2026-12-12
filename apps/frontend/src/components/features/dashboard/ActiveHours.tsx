'use client';

import { useId, useState } from 'react';
import { useActiveHours } from '@/lib/hooks';
import { useT, type Translate } from '@/components/providers/useT';
import { Select } from '@/components/ui/Select';
import { ActiveHoursHeatmap } from '@/components/features/console-shared/ActiveHoursHeatmap';
import type { ActiveHoursPeriod } from '@/lib/api/user';

function periodLabel(period: ActiveHoursPeriod, t: Translate): string {
  if (period === '7d') return t('dashboard.active_hours.period_7d', 'Last 7 days');
  if (period === '90d') return t('dashboard.active_hours.period_90d', 'Last 90 days');
  return t('dashboard.active_hours.period_30d', 'Last 30 days');
}

/**
 * Home's active-hours card: when the account sends requests, by weekday and
 * hour of the day in the browser's time zone, over the last 7, 30 or 90 days.
 */
export function ActiveHours(): JSX.Element {
  const t = useT();
  const titleId = useId();
  const [period, setPeriod] = useState<ActiveHoursPeriod>('30d');
  const { data, isLoading, error } = useActiveHours(period);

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
            {t('dashboard.active_hours.title', 'Active hours')}
          </h2>
          <p className="mt-0.5 text-xs text-gray-500">
            {t(
              'dashboard.active_hours.subtitle',
              'When you send requests, by weekday and hour, on your own clock.',
            )}
          </p>
        </div>
        <Select<ActiveHoursPeriod>
          value={period}
          onValueChange={setPeriod}
          options={(['7d', '30d', '90d'] as const).map((value) => ({
            value,
            label: periodLabel(value, t),
          }))}
          aria-label={t('dashboard.active_hours.period', 'Active hours period')}
          className="w-36 shrink-0"
        />
      </div>

      {/* A failed refresh keeps the figures it had: only nothing to show is a failure. */}
      {error && !data && (
        <div className="rounded-md bg-red-50 px-4 py-3 text-red-700 ring-1 ring-inset ring-red-200">
          {t(
            'dashboard.active_hours.load_failed',
            'Failed to load your active hours. Please try again later.',
          )}
        </div>
      )}

      {isLoading && (
        <div className="flex justify-center py-8">
          <div className="h-8 w-8 animate-spin rounded-full border-4 border-gray-300 border-t-blue-600"></div>
        </div>
      )}

      {!isLoading && data && <ActiveHoursHeatmap data={data} />}
    </section>
  );
}
