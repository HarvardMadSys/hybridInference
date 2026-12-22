/**
 * The admin Batches page's lists in words: the sentence and order of the open
 * batches, each batch's progress and finish estimate, and each owner's usage.
 * Pure: times are epoch seconds, and the time to measure against is passed in.
 */

import { countText, exactText } from '@/components/features/admin/batchHealthText';
import type { BatchLiveGroup, BatchLiveState } from '@/components/features/admin/batchLiveState';
import {
  compactNumber,
  durationText,
  estimatedFinish,
  summaryOutcomeCounts,
} from '@/components/features/admin/batchUsage';
import { outcomeCounts } from '@/components/features/batches/batchText';
import type { AdminBatchSummary, BatchCategory, ConsoleBatch } from '@/lib/api/batches';

const n = (value: number) => value.toLocaleString('en-US');

// -- the open batches ------------------------------------------------------------

/** The order of the open list: what runs, then what waits, then what is paused, then the rest. */
const GROUP_ORDER: Record<BatchLiveGroup, number> = { running: 0, waiting: 1, paused: 2, other: 3 };

/** Open batches by state group, newest first within each. */
export function sortOpenBatches<T extends { batch: ConsoleBatch; state: BatchLiveState }>(
  rows: readonly T[],
): T[] {
  return [...rows].sort(
    (a, b) =>
      GROUP_ORDER[a.state.group] - GROUP_ORDER[b.state.group] ||
      (b.batch.created_at ?? 0) - (a.batch.created_at ?? 0) ||
      (a.batch.id < b.batch.id ? 1 : a.batch.id > b.batch.id ? -1 : 0),
  );
}

/**
 * The open batches in one sentence, counting batches only: "12 open batches:
 * 5 running, 6 waiting, 1 paused." Parts that count none are left out; the
 * rest (cancelling, or a gateway that cannot tell) go by their own label.
 */
export function openBatchesSentence(states: readonly BatchLiveState[]): string {
  if (states.length === 0) return 'No open batches.';
  const counts = new Map<string, number>();
  for (const group of ['running', 'waiting', 'paused'] as const) {
    const count = states.filter((state) => state.group === group).length;
    if (count > 0) counts.set(group, count);
  }
  for (const state of states) {
    if (state.group !== 'other') continue;
    const label = state.label.toLowerCase();
    counts.set(label, (counts.get(label) ?? 0) + 1);
  }
  const parts = [...counts].map(([label, count]) => `${n(count)} ${label}`);
  return `${countText(states.length, 'open batch', 'open batches')}: ${parts.join(', ')}.`;
}

// -- the finished batches --------------------------------------------------------

/** Which finished batches to list: every one, or one category of them. */
export type FinishedFilter = '' | Exclude<BatchCategory, 'processing'>;

export const FINISHED_FILTERS: readonly { value: FinishedFilter; label: string; help: string }[] = [
  { value: '', label: 'All', help: 'Every finished batch' },
  { value: 'completed', label: 'Completed', help: 'Every request succeeded' },
  {
    value: 'issues',
    label: 'With failures',
    help: 'Failed, expired, or completed with requests that failed',
  },
  { value: 'cancelled', label: 'Cancelled', help: 'Cancelled before every request ran' },
];

// -- a batch's progress ----------------------------------------------------------

/** A batch's requests by where they stand; the parts add up to `total`. */
export interface BatchProgress {
  total: number;
  succeeded: number;
  /** Ran and failed; expired ones are in `notRun`. */
  failed: number;
  /** Never ran: their window closed first, or a cancel came first. */
  notRun: number;
  /** Running now. */
  running: number;
  /** Not ended and not running (or, without `split`, not ended). */
  waiting: number;
  /** The gateway told running from waiting (an open batch's `activity`). */
  split: boolean;
}

export function batchProgress(batch: ConsoleBatch): BatchProgress {
  const counts = outcomeCounts(batch);
  // Requests left running by a stopped worker are not running: they wait to restart.
  const running = Math.min(batch.activity?.running ?? 0, counts.unfinished);
  return {
    total: counts.total,
    succeeded: counts.succeeded,
    failed: counts.failed,
    notRun: counts.expired + counts.cancelled,
    running,
    waiting: counts.unfinished - running,
    split: Boolean(batch.activity),
  };
}

/**
 * The progress line: how many requests are done while a batch is open, how
 * many succeeded once it is finished (its state says how the rest ended).
 */
export function progressText(progress: BatchProgress, finished: boolean): string {
  const { total, succeeded, failed, notRun } = progress;
  if (total === 0) return finished ? 'No requests' : 'No requests yet';
  const of = `of ${countText(total, 'request', 'requests')}`;
  return finished
    ? `${n(succeeded)} ${of} succeeded`
    : `${n(succeeded + failed + notRun)} ${of} done`;
}

/** The parts of the progress bar, in its order, with their colours. */
export const PROGRESS_PARTS = [
  { key: 'succeeded', label: 'succeeded', swatch: 'bg-emerald-500' },
  { key: 'failed', label: 'failed', swatch: 'bg-red-500' },
  { key: 'running', label: 'running', swatch: 'bg-blue-500' },
  { key: 'waiting', label: 'waiting', swatch: 'bg-gray-300' },
  { key: 'notRun', label: 'not run', swatch: 'bg-gray-400' },
] as const;

/** Each part present in words, for the bar's accessible name: "6 succeeded, 2 running". */
export function progressParts(
  progress: BatchProgress,
): { key: (typeof PROGRESS_PARTS)[number]['key']; text: string; swatch: string; count: number }[] {
  return PROGRESS_PARTS.filter(({ key }) => progress[key] > 0).map(({ key, label, swatch }) => ({
    key,
    swatch,
    count: progress[key],
    text: `${n(progress[key])} ${key === 'waiting' && !progress.split ? 'not finished' : label}`,
  }));
}

/** When a running batch should finish at its pace so far, or whether its window closes first. */
export interface FinishText {
  text: string;
  title: string;
  /** Its window closes first: the requests not started by then expire. */
  late: boolean;
}

/**
 * How long is left, as roughly as an extrapolation knows it: to five minutes
 * under an hour, to half an hour under ten hours, then to the hour, and in
 * days from two days on: "35 min", "1.5 h", "14 h", "3 d".
 */
export function roughDurationText(seconds: number): string {
  const minutes = seconds / 60;
  if (minutes < 57.5) return `${Math.max(5, Math.round(minutes / 5) * 5)} min`;
  const hours = minutes / 60;
  if (hours < 9.75) return `${(Math.round(hours * 2) / 2).toLocaleString('en-US')} h`;
  if (hours < 47.5) return `${Math.round(hours)} h`;
  return `${Math.round(hours / 24)} d`;
}

/**
 * A running batch's finish, extrapolated from the requests done since
 * `start` (by default when it became runnable); null when there is no pace to
 * go by. Shown only while requests run, since the pace says nothing about how
 * long a wait lasts. The row text is rough; the title has the pace and the
 * time.
 */
export function finishText(
  batch: ConsoleBatch,
  now: number,
  start: number | null = batch.started_at,
): FinishText | null {
  const estimate = estimatedFinish({ ...batch, started_at: start }, now);
  if (!estimate || start === null) return null;
  const { completed, failed, total } = batch.request_counts;
  const done = completed + failed + batch.cancelled;
  const pace = `At the pace so far (${n(done)} of ${countText(total, 'request', 'requests')} in ${durationText(
    now - start,
  )}), it finishes in about ${durationText(estimate.in)}, around ${exactText(estimate.at)}.`;
  if (estimate.afterWindow && batch.expires_at) {
    return {
      text: 'Won’t finish before its window closes',
      title: `${pace} Its window closes ${exactText(batch.expires_at)}; requests not started by then expire.`,
      late: true,
    };
  }
  return { text: `about ${roughDurationText(estimate.in)} left`, title: pace, late: false };
}

// -- an owner's usage ------------------------------------------------------------

/** An owner's name as the page shows it: display name, else email, else id. */
export function ownerLabel(id: string, name?: string | null, email?: string | null): string {
  return name || email || id;
}

/** An owner's batches: "14", or "14 (2 open)". */
export function ownerBatchesText(
  user: Pick<AdminBatchSummary['totals'], 'batches' | 'active'>,
): string {
  return user.active > 0 ? `${n(user.batches)} (${n(user.active)} open)` : n(user.batches);
}

/**
 * An owner's requests: how many, and under it, when any, how many failed
 * (expired ones with them, said so when there are any). Every part and the
 * tokens on hover. No success share: while batches are open, only the
 * requests that ended would count in it.
 */
export function ownerRequestsText(user: AdminBatchSummary['totals']): {
  text: string;
  /** "12 failed", "12 failed or expired"; null when none did. */
  failed: string | null;
  title: string;
} {
  const counts = summaryOutcomeCounts(user);
  const parts = [
    [counts.succeeded, 'succeeded'],
    [counts.failed, 'failed'],
    [counts.expired, 'expired unrun'],
    [counts.cancelled, 'cancelled'],
    [counts.unfinished, 'not finished'],
  ] as const;
  const outcome = parts
    .filter(([count]) => count > 0)
    .map(([count, label]) => `${n(count)} ${label}`)
    .join(', ');
  const cached =
    user.cache_unrecorded_batches > 0
      ? `${n(user.cached_tokens)} cached (${countText(user.cache_unrecorded_batches, 'batch', 'batches')} ran before cached input was recorded)`
      : `${n(user.cached_tokens)} cached`;
  const tokens = `Tokens: ${compactNumber(user.prompt_tokens)} in, ${compactNumber(user.completion_tokens)} out, ${cached}.`;
  const failed = counts.failed + counts.expired;
  return {
    text: n(counts.total),
    failed:
      failed > 0 ? `${n(failed)} ${counts.expired > 0 ? 'failed or expired' : 'failed'}` : null,
    title: outcome ? `${outcome}. ${tokens}` : tokens,
  };
}
