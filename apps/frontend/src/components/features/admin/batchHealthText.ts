/**
 * Words for what the batch worker reports to administrators: attempt
 * outcomes, pause reasons, counts and short times. Shared by the Batches
 * pages (see batchLiveState.ts) and a batch's diagnostics panel.
 */

import { durationText } from '@/components/features/admin/batchUsage';

/** An attempt's outcome as the gateway records it; null while it runs. */
export const OUTCOME_TEXT: Record<string, { label: string; help: string; tone: string }> = {
  succeeded: {
    label: 'succeeded',
    help: 'Answered successfully.',
    tone: 'bg-green-50 text-green-700',
  },
  retry: {
    label: 'retried',
    help: 'Failed with a retryable error; the request was queued again with a backoff.',
    tone: 'bg-amber-50 text-amber-800',
  },
  failed: {
    label: 'failed',
    help: 'Failed for good: the error is in the request’s result.',
    tone: 'bg-red-50 text-red-700',
  },
  released: {
    label: 'not sent',
    help: 'Put back in the queue before it was sent upstream (a quota or budget pause, a held model, a worker stopping); not billed.',
    tone: 'bg-gray-100 text-gray-700',
  },
  abandoned: {
    label: 'abandoned',
    help: 'Sent upstream, then given up: its worker stopped or its lease ran out. Its cost is unknown.',
    tone: 'bg-orange-50 text-orange-800',
  },
};

const RUNNING_OUTCOME = {
  label: 'running',
  help: 'Not finished yet.',
  tone: 'bg-blue-50 text-blue-700',
};

export function outcomeText(outcome: string | null): { label: string; help: string; tone: string } {
  if (outcome === null) return RUNNING_OUTCOME;
  return OUTCOME_TEXT[outcome] ?? { label: outcome, help: '', tone: 'bg-gray-100 text-gray-700' };
}

/** Why the batches of an owner are paused (`paused_reason`), for administrators. */
export const PAUSE_REASON_TEXT: Record<string, string> = {
  quota: 'Daily quota spent',
  monthly_quota: 'Monthly quota spent',
  key_budget: 'API key budget spent',
  project_budget: 'Project budget spent',
  account_budget: 'Account quota spent',
  organization_suspended: 'Organization suspended',
  role: 'Plan no longer includes Batch',
  other: 'Paused',
};

export function pauseReasonText(reason: string): string {
  return PAUSE_REASON_TEXT[reason] ?? reason;
}

/** A batch request's status, coloured. */
export const ITEM_STATUS_TONE: Record<string, string> = {
  queued: 'bg-gray-100 text-gray-700',
  running: 'bg-blue-50 text-blue-700',
  completed: 'bg-green-50 text-green-700',
  failed: 'bg-red-50 text-red-700',
  expired: 'bg-amber-50 text-amber-800',
  cancelled: 'bg-gray-100 text-gray-700',
};

/** A short span: seconds under a minute, else minutes and up. */
export function spanText(seconds: number): string {
  const whole = Math.max(0, Math.round(seconds));
  return whole < 60 ? `${whole} s` : durationText(whole);
}

/**
 * How long before `now` something happened: "just now" within two seconds,
 * since the gateway's clocks round a second apart, and never "in …".
 */
export function agoText(epoch: number, now: number): string {
  const delta = now - epoch;
  return delta < 2 ? 'just now' : `${spanText(delta)} ago`;
}

/** "in 40 s" ahead of `now`, "3 min ago" behind it. */
export function relativeText(epoch: number, now: number): string {
  const delta = epoch - now;
  return delta >= 0 ? `in ${spanText(delta)}` : `${spanText(-delta)} ago`;
}

/**
 * A time to show on a page: relative words ("3 d ago", "in 2 h", "just now"
 * within two seconds either way), never a clock time, and the full date and
 * time for its `title`.
 */
export function relativeTime(epoch: number, now: number): { text: string; title: string } {
  return {
    text: Math.abs(epoch - now) < 2 ? 'just now' : relativeText(epoch, now),
    title: exactText(epoch),
  };
}

/**
 * When something comes next: "in 2 min", or "soon" once that time has come,
 * since a snapshot ages between refreshes and "3 s ago" would read as missed.
 */
export function untilText(epoch: number, now: number): string {
  return epoch - now >= 1 ? `in ${spanText(epoch - now)}` : 'soon';
}

/** How long a state has lasted: "for 2 h". */
export function forText(since: number, now: number): string {
  return `for ${spanText(now - since)}`;
}

/** A count with its unit: "1,192 requests", "1 batch". */
export function countText(value: number, one: string, many: string): string {
  return `${value.toLocaleString('en-US')} ${value === 1 ? one : many}`;
}

/** A full date and time, for hover text. */
export function exactText(epoch: number): string {
  return new Date(epoch * 1000).toLocaleString('en-US', {
    dateStyle: 'medium',
    timeStyle: 'medium',
  });
}
