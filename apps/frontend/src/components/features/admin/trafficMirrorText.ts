/**
 * Labels and number formats shared by the Mirrors page: the tests table, the
 * editor, the summary and the samples. The gateway's codes are kept as they
 * are in the API (`docs/developer/traffic-mirroring.md`); a code this file
 * does not know is shown as sent, so a newer gateway never shows a blank.
 */

import type {
  TrafficMirrorOutcomeFilter,
  TrafficMirrorSummaryHours,
  TrafficMirrorTarget,
  TrafficMirrorTest,
} from '@/lib/api/admin';

/** Why a test copies nothing now. */
export const INACTIVE_REASON_LABELS: Record<string, string> = {
  stopped: 'Stopped',
  expired: 'Expired',
  mirroring_disabled: 'Mirroring is off',
  target_unavailable: 'Target unavailable',
  snapshot_stale: 'Not reloaded',
};

/** What each inactive reason means, for a hover title. */
export const INACTIVE_REASON_TITLES: Record<string, string> = {
  stopped: 'The test is saved stopped.',
  expired: 'The test ran past its expiry; edit it to run it again.',
  mirroring_disabled: 'Traffic mirroring is switched off for every test.',
  target_unavailable: 'The target cannot take copies now; the row says why.',
  snapshot_stale:
    'This gateway process has not read the tests for a minute, so it copies nothing until it does.',
};

/** The warnings a test's target carries: a short label and what it means. */
export const WARNING_TEXT: Record<string, { label: string; detail: string }> = {
  new_upstream: {
    label: 'New upstream',
    detail: 'The target reaches a host the source model never uses.',
  },
  staging_target: {
    label: 'Staging',
    detail:
      "The target is a staging gateway, which keeps what it receives under its own account, beyond this deployment's account erasure.",
  },
  text_not_stored: {
    label: 'Text not stored',
    detail:
      'The test asks to keep text, but this deployment does not store full content, so only lengths and hashes are kept.',
  },
  circuit_open: {
    label: 'Circuit open',
    detail: "The target's circuit breaker is open: its recent requests failed.",
  },
  unpriced_target: {
    label: 'No price',
    detail: 'The target has no price, so its copies cost nothing toward the daily budget.',
  },
};

/** Why a sample was not copied. */
export const DECLINE_REASON_LABELS: Record<string, string> = {
  global_cap: 'Global in-flight cap',
  test_cap: "Test's in-flight cap",
  target_cap: "Target's in-flight cap",
  backoff: 'Target backing off',
  daily_budget: 'Daily budget reached',
  daily_requests: 'Daily request cap reached',
  target_unavailable: 'Target unavailable',
  capability: 'Target lacks a capability',
  draining: 'Process draining',
};

/** How a copy ended. */
export const COPY_STATUS_LABELS: Record<string, string> = {
  ok: 'OK',
  error: 'Error',
  timeout: 'Timeout',
  no_capacity: 'No capacity',
  not_sent: 'Not sent',
  cancelled: 'Cancelled',
};

/** What the samples list can be narrowed to, in menu order. */
export const OUTCOME_FILTER_OPTIONS: ReadonlyArray<{
  value: TrafficMirrorOutcomeFilter;
  label: string;
}> = [
  { value: 'all', label: 'All samples' },
  { value: 'both_ok', label: 'Both succeeded' },
  { value: 'mirror_failed', label: 'Copy failed' },
  { value: 'primary_failed', label: "User's request failed" },
  { value: 'both_failed', label: 'Both failed' },
  { value: 'answers_differ', label: 'Answers differ' },
  { value: 'declined', label: 'Declined' },
  { value: 'aborted', label: 'Aborted or cancelled' },
  { value: 'incomplete', label: 'Incomplete' },
];

/** The summary windows, as the window control names them. */
export const SUMMARY_WINDOW_OPTIONS: ReadonlyArray<{
  hours: TrafficMirrorSummaryHours;
  label: string;
}> = [
  { hours: 1, label: '1h' },
  { hours: 6, label: '6h' },
  { hours: 24, label: '24h' },
  { hours: 168, label: '7d' },
  { hours: 720, label: '30d' },
];

/** A label, or the code itself when this release does not know it. */
export function labelOf(labels: Record<string, string>, code: string | null | undefined): string {
  if (!code) return '—';
  return labels[code] ?? code;
}

/** Where a test's copies go, in words. */
export function targetLabel(target: TrafficMirrorTarget, sourceModel: string): string {
  if (target.mode === 'router') return `${target.model} (its router)`;
  if (target.route_id === null) return `${target.model} (weighted pick)`;
  return target.model === sourceModel ? target.route_id : `${target.model} · ${target.route_id}`;
}

/** A share in [0, 1] as a percentage, with as many decimals as it needs. */
export function formatPercent(rate: number | null | undefined, digits?: number): string {
  if (rate === null || rate === undefined || !Number.isFinite(rate)) return '—';
  const pct = rate * 100;
  if (digits !== undefined) return `${pct.toFixed(digits)}%`;
  if (pct === 0) return '0%';
  if (Math.abs(pct) < 0.1) return `${pct.toPrecision(1)}%`;
  return `${Number(pct.toFixed(Math.abs(pct) < 10 ? 2 : 1))}%`;
}

/** A difference in percentage points, signed. */
export function formatPoints(delta: number | null | undefined): string {
  if (delta === null || delta === undefined || !Number.isFinite(delta)) return '—';
  const points = delta * 100;
  return `${points > 0 ? '+' : ''}${points.toFixed(1)} pp`;
}

export function formatCount(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return '—';
  return Math.round(value).toLocaleString('en-US');
}

/** Milliseconds, rounded, or seconds once they run long. */
export function formatMs(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return '—';
  if (Math.abs(value) >= 10_000) return `${(value / 1000).toFixed(1)} s`;
  return `${Math.round(value).toLocaleString('en-US')} ms`;
}

/** US dollars, with the precision a per-request cost needs. */
export function formatUsd(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return '—';
  const abs = Math.abs(value);
  const digits = abs === 0 ? 2 : abs < 0.01 ? 6 : abs < 1 ? 4 : 2;
  return `${value < 0 ? '-' : ''}$${abs.toFixed(digits)}`;
}

/** The unit each compared measurement is shown in. */
export const METRIC_TEXT: ReadonlyArray<{
  key: string;
  label: string;
  format: (value: number | null | undefined) => string;
}> = [
  { key: 'latency_ms', label: 'Latency', format: formatMs },
  { key: 'ttft_ms', label: 'Time to first token', format: formatMs },
  { key: 'completion_tokens', label: 'Completion tokens', format: formatCount },
  { key: 'response_chars', label: 'Answer length (chars)', format: formatCount },
  { key: 'cost_usd', label: 'Cost', format: formatUsd },
];

/** A signed difference in a measurement's own unit. */
export function formatSigned(
  value: number | null | undefined,
  format: (value: number | null | undefined) => string,
): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return '—';
  if (value === 0) return format(0);
  return `${value > 0 ? '+' : '−'}${format(Math.abs(value))}`;
}

/** A 95% confidence interval in a measurement's unit, or a dash without one. */
export function formatInterval(
  low: number | null | undefined,
  high: number | null | undefined,
  format: (value: number | null | undefined) => string,
): string {
  if (low === null || low === undefined || high === null || high === undefined) return '—';
  return `${formatSigned(low, format)} to ${formatSigned(high, format)}`;
}

/** A date and time in the viewer's zone, short. */
export function formatWhen(iso: string | null | undefined): string {
  if (!iso) return '—';
  const at = new Date(iso);
  if (Number.isNaN(at.getTime())) return iso;
  return at.toLocaleString('en-US', {
    month: 'short',
    day: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
  });
}

/** Whether a test's expiry has passed. */
export function hasExpired(test: Pick<TrafficMirrorTest, 'expires_at'>, now = Date.now()): boolean {
  return new Date(test.expires_at).getTime() <= now;
}
