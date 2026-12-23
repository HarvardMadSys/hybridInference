import { moneyAmount } from '@/lib/utils/money';
import type { CostHistoryPoint } from '../types';

/** The days before today that the anomaly rule averages over. */
export const PRIOR_DAYS = 7;
/** The days to ask the history for: today, which it includes, and those before it. */
export const COST_HISTORY_DAYS = PRIOR_DAYS + 1;
/** The days of the trend line, today included. */
const TREND_DAYS = 7;

/** The day `count` days before `day`, both `YYYY-MM-DD` in UTC, as the history names days. */
export function daysBefore(day: string, count: number): string {
  const date = new Date(`${day}T00:00:00Z`);
  date.setUTCDate(date.getUTCDate() - count);
  return date.toISOString().slice(0, 10);
}

/**
 * The spend of each of the 7 days up to `today`, the oldest first. The history
 * leaves out a day without spend: here it is 0. Empty when none of them has any.
 */
export function trendCosts(history: CostHistoryPoint[], today: string): Array<number | null> {
  const byDay = new Map(history.map((point) => [point.day, point]));
  const days = Array.from({ length: TREND_DAYS }, (_, i) => daysBefore(today, TREND_DAYS - 1 - i));
  if (!days.some((day) => byDay.has(day))) return [];
  return days.map((day) => {
    const point = byDay.get(day);
    return point ? moneyAmount(point, 'cost') : 0;
  });
}
