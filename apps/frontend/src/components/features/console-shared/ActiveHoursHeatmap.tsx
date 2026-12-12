'use client';

import { useT, type Translate } from '@/components/providers/useT';
import { useFormatter, type Formatter } from '@/lib/i18n/useFormatter';
import { fill } from '@/lib/utils/interpolate';
import type { ActiveHours, ActiveHoursCell } from '@/lib/api/user';

/**
 * The fills of a cell, from no requests to the busiest hour of the week: gray,
 * then one blue ramp light to dark (the sequential steps 100, 250, 400, 550 and
 * 700 of the charts' palette).
 */
export const LEVEL_FILLS = ['#f3f4f6', '#cce3fd', '#84b9f3', '#338ced', '#1b64be', '#0e3d7e'];

/** A Monday at midnight UTC: the days and hours are named from the week it starts. */
const MONDAY = Date.UTC(2026, 11, 7);
const HOUR_MS = 3_600_000;

/** Every third hour is named above the grid: there is room for no more. */
const LABELLED_HOUR = 3;

/**
 * The level of a cell with `requests` when the busiest has `most`: 0 for none,
 * else 1 to 5. On a square-root scale, so that the quieter hours of an account
 * with one burst still show.
 */
export function level(requests: number, most: number): number {
  if (requests <= 0 || most <= 0) return 0;
  const steps = LEVEL_FILLS.length - 1;
  return Math.min(steps, Math.max(1, Math.ceil(Math.sqrt(requests / most) * steps)));
}

/** The busiest hour of the week: the most requests, the earliest of a tie. Null for none. */
export function busiest(cells: ActiveHoursCell[]): ActiveHoursCell | null {
  let best: ActiveHoursCell | null = null;
  for (const cell of cells) {
    if (cell.requests > 0 && (best == null || cell.requests > best.requests)) best = cell;
  }
  return best;
}

function weekdayName(weekday: number, fmt: Formatter, width: 'short' | 'long'): string {
  return fmt.date(MONDAY + weekday * 24 * HOUR_MS, { weekday: width, timeZone: 'UTC' });
}

function hourName(hour: number, fmt: Formatter): string {
  return fmt.dateTime(MONDAY + hour * HOUR_MS, { hour: 'numeric', timeZone: 'UTC' });
}

function clock(hour: number, fmt: Formatter): string {
  return fmt.dateTime(MONDAY + hour * HOUR_MS, {
    hour: '2-digit',
    minute: '2-digit',
    hourCycle: 'h23',
    timeZone: 'UTC',
  });
}

/** One cell in words: "Tuesday 14:00–15:00: 32 requests, in 3 active hours". */
function cellLabel(
  weekday: number,
  hour: number,
  cell: ActiveHoursCell | undefined,
  t: Translate,
  fmt: Formatter,
): string {
  const when = fill(t('console.active_hours.cell_when', '{weekday} {from}–{to}'), {
    weekday: weekdayName(weekday, fmt, 'long'),
    from: clock(hour, fmt),
    to: clock((hour + 1) % 24, fmt),
  });
  if (!cell || cell.requests === 0) {
    return fill(t('console.active_hours.cell_none', '{when}: no requests'), { when });
  }
  return fill(
    t('console.active_hours.cell_some', '{when}: {requests} requests, in {hours} active hours'),
    { when, requests: fmt.number(cell.requests), hours: fmt.number(cell.active_hours) },
  );
}

function Figure({ label, value, note }: { label: string; value: string; note?: string }) {
  return (
    <div className="min-w-0">
      <dt className="text-xs text-gray-500">{label}</dt>
      <dd className="mt-0.5 text-lg font-semibold tabular-nums text-gray-900">{value}</dd>
      {note && <dd className="text-xs text-gray-500">{note}</dd>}
    </div>
  );
}

/**
 * When an account is active: its active hours and days, its busiest hour, and a
 * grid of its requests by weekday (rows, Monday first) and hour of the day
 * (columns), in the time zone the gateway counted them in. Each cell names its
 * hour and figures on hover and to a screen reader.
 *
 * Shared by the user dashboard and the user detail of Admin → Users; the caller
 * reads the figures and draws the frame.
 */
export function ActiveHoursHeatmap({ data }: { data: ActiveHours }): JSX.Element {
  const t = useT();
  const fmt = useFormatter();

  if (data.cells == null || data.active_hours == null || data.active_days == null) {
    return (
      <p className="rounded-md bg-gray-50 px-4 py-3 text-sm text-gray-600 ring-1 ring-inset ring-gray-200">
        {t(
          'console.active_hours.unavailable',
          'The active hours could not be read just now. They will be read again shortly.',
        )}
      </p>
    );
  }
  if (!data.requests) {
    return (
      <p className="py-6 text-center text-sm text-gray-500">
        {t('console.active_hours.empty', 'No requests in this period.')}
      </p>
    );
  }

  const byCell = new Map(data.cells.map((cell) => [cell.weekday * 24 + cell.hour, cell]));
  const peak = busiest(data.cells);
  const most = peak?.requests ?? 0;
  const tableLabel = t('console.active_hours.table', 'Requests by weekday and hour of the day');
  const hours = Array.from({ length: 24 }, (_, hour) => hour);

  return (
    <div className="space-y-4">
      <dl className="grid grid-cols-2 gap-4 sm:grid-cols-4">
        <Figure
          label={t('console.active_hours.active_hours', 'Active hours')}
          value={fmt.number(data.active_hours)}
          note={fill(t('console.active_hours.of_hours', 'of {count} hours'), {
            count: fmt.number(data.window_hours),
          })}
        />
        <Figure
          label={t('console.active_hours.active_days', 'Active days')}
          value={fmt.number(data.active_days)}
          note={fill(t('console.active_hours.of_days', 'of {count} days'), {
            count: fmt.number(data.days),
          })}
        />
        <Figure
          label={t('console.active_hours.busiest', 'Busiest hour')}
          value={
            peak
              ? fill(t('console.active_hours.busiest_value', '{weekday} {hour}'), {
                  weekday: weekdayName(peak.weekday, fmt, 'short'),
                  hour: clock(peak.hour, fmt),
                })
              : '—'
          }
          note={
            peak
              ? fill(t('console.active_hours.requests_count', '{count} requests'), {
                  count: fmt.number(peak.requests),
                })
              : undefined
          }
        />
        <Figure
          label={t('console.active_hours.requests', 'Requests')}
          value={fmt.number(data.requests)}
        />
      </dl>

      <div className="-mx-1 overflow-x-auto px-1">
        <table
          className="w-full min-w-[20rem] table-fixed border-separate border-spacing-[2px]"
          aria-label={tableLabel}
        >
          <thead>
            <tr>
              <th scope="col" className="w-10">
                <span className="sr-only">{t('console.active_hours.weekday', 'Weekday')}</span>
              </th>
              {hours.map((hour) => (
                <th
                  key={hour}
                  scope="col"
                  className="overflow-visible whitespace-nowrap text-left text-[10px] font-normal text-gray-500"
                >
                  <span aria-hidden={hour % LABELLED_HOUR !== 0}>
                    {hour % LABELLED_HOUR === 0 ? hourName(hour, fmt) : ''}
                  </span>
                  <span className="sr-only">{clock(hour, fmt)}</span>
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {Array.from({ length: 7 }, (_, weekday) => (
              <tr key={weekday}>
                <th
                  scope="row"
                  className="whitespace-nowrap pr-1 text-left text-[11px] font-normal text-gray-500"
                >
                  {weekdayName(weekday, fmt, 'short')}
                </th>
                {hours.map((hour) => {
                  const cell = byCell.get(weekday * 24 + hour);
                  const label = cellLabel(weekday, hour, cell, t, fmt);
                  return (
                    <td key={hour} className="p-0" title={label}>
                      <span
                        aria-hidden="true"
                        data-level={level(cell?.requests ?? 0, most)}
                        className="block h-4 rounded-[3px] sm:h-5"
                        style={{ backgroundColor: LEVEL_FILLS[level(cell?.requests ?? 0, most)] }}
                      />
                      <span className="sr-only">{label}</span>
                    </td>
                  );
                })}
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-gray-500">
        <span>
          {fill(t('console.active_hours.timezone', 'Times in {timezone}.'), {
            timezone: data.timezone,
          })}
        </span>
        <span className="inline-flex items-center gap-1" aria-hidden="true">
          {t('console.active_hours.fewer', 'Fewer')}
          {LEVEL_FILLS.map((color) => (
            <span
              key={color}
              className="inline-block h-3 w-3 rounded-[3px]"
              style={{ backgroundColor: color }}
            />
          ))}
          {t('console.active_hours.more', 'More')}
        </span>
      </div>
    </div>
  );
}
