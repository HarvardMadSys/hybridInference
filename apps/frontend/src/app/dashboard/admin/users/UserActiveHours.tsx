'use client';

import { useEffect, useState } from 'react';
import clsx from 'clsx';
import { ActiveHoursHeatmap } from '@/components/features/console-shared/ActiveHoursHeatmap';
import { getUserActiveHours } from '@/lib/api/admin';
import type { ActiveHours } from '@/lib/api/user';
import { getErrorMessage } from '@/lib/utils/errors';

/** The windows an administrator can look back over, in days. */
const WINDOWS = [7, 30, 90] as const;
type Window = (typeof WINDOWS)[number];

/**
 * When a user is active, in the admin user detail panel: their requests by
 * weekday and hour of the day over the last 7, 30 or 90 days, in the
 * administrator's own time zone, as the user's dashboard shows them on theirs.
 * Read when the panel opens: one bounded read of the user's request times,
 * which the gateway keeps for a minute.
 */
export function UserActiveHours({ userId }: { userId: string }) {
  const [days, setDays] = useState<Window>(30);
  const [data, setData] = useState<ActiveHours | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    setError(null);
    void (async () => {
      try {
        const result = await getUserActiveHours(userId, days);
        if (!cancelled) setData(result);
      } catch (err) {
        if (!cancelled) {
          // The window shown would no longer be the one chosen.
          setData(null);
          setError(getErrorMessage(err));
        }
      } finally {
        if (!cancelled) setLoading(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [userId, days]);

  return (
    <div className="space-y-3 rounded-lg border border-gray-200 bg-white p-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="text-[11px] font-medium uppercase tracking-wide text-gray-500">
          Active hours
          <span className="ml-1 normal-case text-gray-500">— when this user sends requests</span>
        </div>
        <div
          role="group"
          aria-label="Active hours window"
          className="inline-flex rounded-md bg-gray-100 p-0.5"
        >
          {WINDOWS.map((window) => (
            <button
              key={window}
              type="button"
              aria-pressed={days === window}
              onClick={() => setDays(window)}
              className={clsx(
                'rounded px-2.5 py-1 text-xs font-medium transition',
                days === window
                  ? 'bg-white text-gray-900 shadow-sm'
                  : 'text-gray-500 hover:text-gray-900',
              )}
            >
              {window}d
            </button>
          ))}
        </div>
      </div>
      {error && <div className="text-[12px] text-red-600">Failed to load: {error}</div>}
      {loading && !data && <div className="h-48 animate-pulse rounded bg-gray-50" />}
      {data && (
        <div className={clsx(loading && 'opacity-60 transition-opacity')}>
          <ActiveHoursHeatmap data={data} />
        </div>
      )}
    </div>
  );
}
