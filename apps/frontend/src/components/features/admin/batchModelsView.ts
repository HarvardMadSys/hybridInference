/**
 * What Admin → Batches → Models lists, in its order and its words: the
 * models with batch work, and the jobs of the on-demand GPU host. Pure:
 * times are epoch seconds, and the time to measure against is passed in.
 */

import {
  countText,
  exactText,
  spanText,
  untilText,
} from '@/components/features/admin/batchHealthText';
import {
  gpuJobState,
  type GpuJobState,
  type LiveTone,
  type ModelLiveKind,
  type ModelLiveState,
} from '@/components/features/admin/batchLiveState';
import type {
  BatchHealthModel,
  ModelQueue,
  ModelQueueFailedNode,
  ModelQueueJob,
  ModelQueueModel,
  ModelQueuePolicy,
} from '@/lib/api/batches';

const n = (value: number) => value.toLocaleString('en-US');

/** A short line under a number, with its exact meaning or time for a title. */
export interface Note {
  text: string;
  title?: string;
}

// -- models with batch work -------------------------------------------------------

export interface ModelRow {
  model: BatchHealthModel;
  state: ModelLiveState;
}

/** Stuck first, since an administrator acts on those; then waiting, running, nothing to watch. */
const TONE_RANK: Record<LiveTone, number> = { blocked: 0, waiting: 1, running: 2, neutral: 3 };

export function sortModelRows(rows: ModelRow[]): ModelRow[] {
  return [...rows].sort(
    (a, b) =>
      TONE_RANK[a.state.tone] - TONE_RANK[b.state.tone] ||
      a.model.model_id.localeCompare(b.model.model_id),
  );
}

/** States in which the model takes work, so a request's own retry delay is worth naming. */
const MOVING = new Set<ModelLiveKind>(['running', 'full', 'starting']);

/**
 * A model's queued requests, every kind together so the count matches the
 * GPU host's, with the notes that say which of them do not wait on the model
 * itself. A part the state already names is not repeated.
 */
export function waitingCell(
  model: BatchHealthModel,
  state: ModelLiveState,
  now: number,
): { total: number; notes: Note[] } {
  const notes: Note[] = [];
  if (model.ready > 0 && model.oldest_ready_at !== null) {
    notes.push({
      text: `oldest ${spanText(now - model.oldest_ready_at)}`,
      title: `Waiting since ${exactText(model.oldest_ready_at)}`,
    });
  }
  if (model.backing_off > 0 && model.next_retry_at !== null && MOVING.has(state.kind)) {
    notes.push({
      text: `next try ${untilText(model.next_retry_at, now)}`,
      title: `${countText(model.backing_off, 'request waits', 'requests wait')} out a delay before trying again, the first until ${exactText(model.next_retry_at)}`,
    });
  }
  if (model.paused > 0 && state.kind !== 'owner_paused') {
    notes.push({
      text: `${n(model.paused)} paused for their owners`,
      // Every reason a batch is paused for its owner, as the model's state words them.
      title:
        'In batches paused for their owners (a spent quota or budget, their plan or a suspended organization)',
    });
  }
  if (model.held > 0 && state.kind !== 'held') {
    notes.push({
      text: `${n(model.held)} not runnable now`,
      title: 'In batches being prepared, cancelled or past their window',
    });
  }
  return { total: model.ready + model.backing_off + model.paused + model.held, notes };
}

// -- the on-demand GPU host -------------------------------------------------------

export interface GpuJobRow {
  model: ModelQueueModel;
  job: GpuJobState;
  /** A serving model's next job, queued ahead of the walltime to take over from it. */
  successor?: ModelQueueJob;
}

/** Furthest from serving first: requests with no job at all, then a job waiting for a node. */
const JOB_RANK: Record<GpuJobState['kind'], number> = {
  none: 0,
  pending: 1,
  starting: 2,
  serving: 3,
};

/**
 * The host's models worth a row, those with a job or with batch requests
 * waiting, furthest from serving first; and the rest, idle without either.
 */
export function gpuJobRows(
  queue: ModelQueue,
  now: number,
): { rows: GpuJobRow[]; idle: ModelQueueModel[] } {
  const rows: GpuJobRow[] = [];
  const idle: ModelQueueModel[] = [];
  for (const model of queue.models) {
    const job = gpuJobState(model, now);
    if (job.kind === 'none' && (model.batch_queued ?? 0) === 0) {
      idle.push(model);
      continue;
    }
    const successor =
      job.kind === 'serving' ? model.jobs.find((entry) => entry.state === 'PENDING') : undefined;
    rows.push({ model, job, successor });
  }
  rows.sort(
    (a, b) =>
      JOB_RANK[a.job.kind] - JOB_RANK[b.job.kind] ||
      (b.model.batch_queued ?? 0) - (a.model.batch_queued ?? 0) ||
      a.model.model.localeCompare(b.model.model),
  );
  idle.sort((a, b) => a.model.localeCompare(b.model));
  return { rows, idle };
}

/** A job's scheduler facts for a title: "Job 1001 · PENDING (Priority) · partition gpu". */
export function jobTitle(job: ModelQueueJob): string {
  return [
    job.job_id ? `Job ${job.job_id}` : 'Job',
    job.reason ? `${job.state} (${job.reason})` : job.state,
    job.partition && `partition ${job.partition}`,
    job.nodes && `on ${job.nodes}`,
  ]
    .filter(Boolean)
    .join(' · ');
}

/** A failed node's line; `warn` when every model keeps off the node, so none can use it. */
export interface FailedNodeLine extends Note {
  warn: boolean;
}

/**
 * A node the host keeps jobs off after a job failed there, in one line:
 * "Avoiding node-7 for 5 h more: a job failed there.", with the failed jobs
 * and the models that keep off it in the title. Once every model avoids it,
 * the line names the models whose jobs failed there, from the models' job
 * names, and warns.
 */
export function failedNodeText(
  node: ModelQueueFailedNode,
  models: ModelQueueModel[],
  now: number,
): FailedNodeLine {
  const span =
    node.avoided_until !== null && node.avoided_until > now
      ? ` for ${spanText(node.avoided_until - now)} more`
      : '';
  let text: string;
  if (node.avoided_by_all) {
    const names = [
      ...new Set(
        node.jobs.map((name) => models.find((model) => model.job_name === name)?.model ?? name),
      ),
    ];
    const whose = names.length > 0 ? `jobs of ${names.join(', ')}` : 'jobs';
    text = `Every model avoids ${node.node}${span}: ${whose} failed there.`;
  } else {
    const failed = node.jobs.length > 1 ? `${n(node.jobs.length)} jobs` : 'a job';
    text = `Avoiding ${node.node}${span}: ${failed} failed there.`;
  }
  const avoiders = node.avoided_by_all
    ? []
    : models.filter((model) => model.avoided_nodes.includes(node.node)).map((model) => model.model);
  return {
    text,
    warn: node.avoided_by_all,
    title:
      [
        node.avoided_until !== null && `Avoided until ${exactText(node.avoided_until)}`,
        avoiders.length > 0 && `Kept off by the next jobs of: ${avoiders.join(', ')}`,
        node.jobs.length > 0 && `Failed jobs: ${node.jobs.join(', ')}`,
      ]
        .filter(Boolean)
        .join('\n') || undefined,
  };
}

/** How the host manages its jobs, as one sentence; null when it reports no policy. */
export function hostPolicyText(policy: ModelQueuePolicy | null): string | null {
  if (!policy) return null;
  const parts = [
    policy.pending_idle_cancel_seconds &&
      `a job waiting for a node is cancelled after ${spanText(policy.pending_idle_cancel_seconds)} without a request`,
    policy.running_idle_stop_seconds &&
      `a serving job is stopped after ${spanText(policy.running_idle_stop_seconds)} without one`,
    policy.renew_before_seconds &&
      `a model still in demand gets its next job ${spanText(policy.renew_before_seconds)} before the walltime ends, to take over at the walltime`,
    policy.node_avoid_seconds &&
      `a node where a job failed is avoided for ${spanText(policy.node_avoid_seconds)}, by every model once jobs of two have failed there`,
  ].filter(Boolean);
  return parts.length ? `On this host, ${parts.join('; ')}.` : null;
}
