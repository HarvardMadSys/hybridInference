import { moneyAmount } from '@/lib/utils/money';
import type { CostHistoryPoint } from '../types';
import { daysBefore, PRIOR_DAYS } from './costHistory';

const MIN_HISTORY_DAYS = 3;
const MIN_TODAY_FLOOR_USD = 1.0;
const MULTIPLIER = 5.0;
// The gateway compares decimals. Without this, a spend of exactly 5 times the
// average could miss the mark by a floating-point rounding error.
const ROUNDING = 1e-9;

/**
 * Whether an active account's spend on `today` (`YYYY-MM-DD`, UTC) is an
 * anomaly, by the rule of the gateway's Anomalies card and view
 * (`get_users_summary`): at least $1, and at least 5 times the average of the
 * 7 days before. The average is over the days that have an entry, of which
 * there must be 3; the history leaves out a day without requests.
 */
export function isAnomalous(history: CostHistoryPoint[], today: string): boolean {
  const current = history.find((point) => point.day === today);
  if (!current || Number(current.cost_usd) < MIN_TODAY_FLOOR_USD) return false;

  const first = daysBefore(today, PRIOR_DAYS);
  const prior = history.filter((point) => point.day >= first && point.day < today);
  if (prior.length < MIN_HISTORY_DAYS) return false;

  const total = prior.reduce((sum, point) => sum + (moneyAmount(point, 'cost') ?? 0), 0);
  const average = total / prior.length;
  if (average <= 0) return false;

  return (moneyAmount(current, 'cost') ?? 0) / average >= MULTIPLIER - ROUNDING;
}
