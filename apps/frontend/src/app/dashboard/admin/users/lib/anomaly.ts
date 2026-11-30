const MIN_HISTORY_DAYS = 3;
const MIN_TODAY_FLOOR_USD = 1.0;
const MULTIPLIER = 5.0;

export function isAnomalous(todayCostUsd: number, priorDailyCostsUsd: number[]): boolean {
  if (priorDailyCostsUsd.length < MIN_HISTORY_DAYS) return false;
  if (todayCostUsd < MIN_TODAY_FLOOR_USD) return false;

  const sum = priorDailyCostsUsd.reduce((a, b) => a + b, 0);
  const avg = sum / priorDailyCostsUsd.length;
  if (avg <= 0) return false;

  return todayCostUsd / avg >= MULTIPLIER;
}
