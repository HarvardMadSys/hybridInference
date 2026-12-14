/**
 * What batch work is doing now, in plain words, for the admin Batches pages:
 * the state of each model with batch work, the state of each batch, and the
 * deployment-wide faults the section banner shows. Pure: times are epoch
 * seconds, and the time to measure against is passed in.
 *
 * The words name states ("Waiting for a GPU"), not the worker's mechanisms
 * (holds, leases, claims); those go in `help`, for a title. Processes are
 * named only where more than one gateway process runs batch work.
 */

import {
  countText,
  forText,
  pauseReasonText,
  spanText,
  untilText,
} from '@/components/features/admin/batchHealthText';
import {
  BATCH_SETTINGS_PATH,
  LAB_MACHINES_PATH,
  batchModelErrorsHref,
} from '@/components/features/admin/batchRoutes';
import type {
  BatchHealth,
  BatchHealthModel,
  BatchOwnerHold,
  ConsoleBatch,
  ModelQueue,
  ModelQueueJob,
  ModelQueueModel,
} from '@/lib/api/batches';

/**
 * How a state reads at a glance: work moving (`running`), waiting for
 * something that comes by itself (`waiting`), stuck until an administrator
 * acts or for good (`blocked`), or nothing to watch (`neutral`).
 */
export type LiveTone = 'running' | 'waiting' | 'blocked' | 'neutral';

/** The colours of a state's pill; add them to `PILL`. */
export const LIVE_TONE_PILL: Record<LiveTone, string> = {
  running: 'bg-blue-50 text-blue-700',
  waiting: 'bg-amber-50 text-amber-800',
  blocked: 'bg-red-50 text-red-700',
  neutral: 'bg-gray-100 text-gray-700',
};

/** Where an administrator acts on a state. */
export interface LiveLink {
  href: string;
  label: string;
}

const n = (value: number) => value.toLocaleString('en-US');

// -- on-demand GPU jobs ---------------------------------------------------------

/** A pending job's reason as the scheduler gives it, in words; others stay as given. */
const PENDING_REASON_TEXT: Record<string, string> = {
  Priority: 'behind higher-priority jobs',
  Resources: 'no free GPU of the right type',
};

export function pendingReasonText(reason: string): string {
  return PENDING_REASON_TEXT[reason] ?? reason;
}

/** Where a model's on-demand GPU job stands, from the host's queue. */
export interface GpuJobState {
  kind: 'pending' | 'starting' | 'serving' | 'none';
  /** "Waiting for a node", "Starting", "Serving" or "No job". */
  label: string;
  /** "behind higher-priority jobs", "ready in about 5 min", "until 3 h from now". */
  detail?: string;
  /** The scheduler's own words ("PENDING (Priority)"), for a title. */
  raw: string;
  /** When the job was submitted (pending) or started (starting, serving). */
  since?: number;
  /** A pending job's estimated start; null when the scheduler gives none. */
  expectedStart?: number | null;
  /** The job described; none for `none`. */
  job?: ModelQueueJob;
}

function jobRaw(job: ModelQueueJob): string {
  return job.reason ? `${job.state} (${job.reason})` : job.state;
}

function pendingJob(job: ModelQueueJob | undefined): GpuJobState {
  return {
    kind: 'pending',
    label: 'Waiting for a node',
    detail: job?.reason ? pendingReasonText(job.reason) : undefined,
    raw: job ? jobRaw(job) : 'PENDING',
    since: job?.submitted_at ?? undefined,
    expectedStart: job?.expected_start_at ?? null,
    job,
  };
}

function servingJob(job: ModelQueueJob | undefined, now: number): GpuJobState {
  const ends = job?.ends_at ?? null;
  return {
    kind: 'serving',
    label: 'Serving',
    detail: ends !== null && ends > now ? `until ${spanText(ends - now)} from now` : undefined,
    raw: job ? jobRaw(job) : 'RUNNING',
    since: job?.started_at ?? undefined,
    job,
  };
}

/**
 * The job that serves, or will serve, a host model: the host's own state
 * decides (`serving`, `loading`, `queued`, `idle`), its jobs give the times.
 */
export function gpuJobState(model: ModelQueueModel, now: number): GpuJobState {
  const running = model.jobs.find((job) => job.state === 'RUNNING');
  const pending = model.jobs.find((job) => job.state === 'PENDING');
  switch (model.state) {
    case 'serving':
      return servingJob(running, now);
    case 'loading': {
      const started = running?.started_at ?? null;
      const estimate = model.startup_estimate_seconds;
      const ready = started !== null && estimate !== null ? started + estimate : null;
      return {
        kind: 'starting',
        label: 'Starting',
        detail:
          ready === null
            ? undefined
            : ready > now
              ? `ready in about ${spanText(ready - now)}`
              : 'should be ready soon',
        raw: running ? jobRaw(running) : model.state,
        since: started ?? undefined,
        job: running,
      };
    }
    case 'queued':
      return pendingJob(pending);
    default:
      // A host that reports a state of its own: go by its jobs.
      if (running) return servingJob(running, now);
      if (pending) return pendingJob(pending);
      return { kind: 'none', label: 'No job', raw: model.state };
  }
}

/** The host model that serves a gateway model, if the host lists one. */
export function queueModelFor(
  queue: ModelQueue | null | undefined,
  modelId: string,
): ModelQueueModel | null {
  return queue?.models.find((model) => model.gateway_models.includes(modelId)) ?? null;
}

// -- a model's state --------------------------------------------------------------

export type ModelLiveKind =
  | 'stopped'
  | 'reserved'
  | 'lab_off'
  | 'gpu_wait'
  | 'error_pause'
  | 'running'
  | 'full'
  | 'retrying'
  | 'owner_paused'
  | 'starting'
  | 'restarting'
  | 'held'
  | 'idle';

export interface ModelLiveState {
  kind: ModelLiveKind;
  /** The pill: "Waiting for a GPU". */
  label: string;
  /** One line under the pill. */
  detail?: string;
  /** How it works, for a title or a line under the detail. */
  help?: string;
  tone: LiveTone;
  /** When the state began (a GPU wait). */
  since?: number;
  /** When it is next looked at again: the GPU check, the next retry. */
  next?: number;
  /** Where the administrator changes it. */
  link?: LiveLink;
}

/** Requests a worker left running when it stopped: "2 requests were left by a stopped process; …". */
function stalledText(count: number): string {
  return count === 1
    ? '1 request was left by a stopped process; it restarts automatically'
    : `${n(count)} requests were left by a stopped process; they restart automatically`;
}

/** Each role's batch limit in words: "free 8, pro 32"; null when no role is capped. */
function roleLimitsText(limits: Record<string, number>): string | null {
  const parts = Object.entries(limits)
    .filter(([, limit]) => limit > 0)
    .map(([role, limit]) => `${role} ${limit}`);
  return parts.length ? parts.join(', ') : null;
}

/** How a GPU wait works, whichever upstream the model waits for. */
const GPU_WAIT_HELP =
  'A model runs only while a GPU serves it: an on-demand GPU job that has started, or a lab machine’s batch engine that is running. Its requests wait without failing or being charged, and start once it is up.';

/** How a GPU wait works for a model whose batch work may wait for a lab machine. */
const LAB_WAIT_HELP =
  'A lab machine’s batch engine stops whenever its owners need its GPUs. Its requests wait without failing or being charged, and start once the engine is up again.';

/** The alternative a model with lab routes adds to its GPU job's state. */
const LAB_ENGINE_DOWN = 'its lab machine’s batch engine is not running';

/**
 * Why a model waits for a GPU, from its GPU job (null when the host lists it
 * not, or was not read) and whether it has lab routes, whose batch engine may
 * be the upstream that queued it: a whole clause for a model's detail, or the
 * short one of a batch row (`short`), which starts in lower case.
 */
function gpuWaitCause(job: GpuJobState | null, lab: boolean, short: boolean): string {
  let cause: string;
  switch (job?.kind) {
    case 'pending': {
      const reason = !short && job.detail ? ` (${job.detail})` : '';
      cause = `Its GPU job is waiting for a node${reason}`;
      break;
    }
    case 'starting':
      cause =
        short || !job.detail
          ? 'Its GPU job is starting'
          : lab
            ? `Its GPU job is starting (${job.detail})`
            : `Its GPU job is starting; ${job.detail}`;
      break;
    case 'serving':
      // The host serves it since the upstream last queued it: the hold, or
      // the probe after it, finds it up.
      cause = lab
        ? 'Its GPU job now serves; its lab machine’s batch engine may not be running'
        : 'Its GPU job now serves; requests start once a check succeeds';
      break;
    case 'none':
      cause = 'Its GPU host has no job for it yet';
      break;
    default:
      // Lab routes and no GPU job known: a lab machine's engine is the likely
      // upstream, but the model may have an on-demand route as well.
      cause = lab
        ? short
          ? 'No GPU runs it yet'
          : 'No GPU runs it now (its lab machine’s batch engine is stopped or starting)'
        : 'Its GPU host has not started it yet';
      return short ? lowerFirst(cause) : cause;
  }
  if (lab && job.kind !== 'serving') cause = `${cause}, or ${LAB_ENGINE_DOWN}`;
  return short ? lowerFirst(cause) : cause;
}

function lowerFirst(text: string): string {
  return `${text[0].toLowerCase()}${text.slice(1)}`;
}

/** A pause reason in a clause: "daily quota spent", keeping "API" whole. */
function reasonClause(reason: string): string {
  const text = pauseReasonText(reason);
  return /^[A-Z][A-Z]/.test(text) ? text : lowerFirst(text);
}

/**
 * What one model's batch work is doing now, from `/admin/batch/health`, and
 * why its requests wait. `queueModel` is the host model that serves it on an
 * on-demand GPU host (`queueModelFor`), which says where its GPU job stands.
 * Times are measured against `health.generated_at`.
 */
export function modelLiveState(
  model: BatchHealthModel,
  health: BatchHealth,
  queueModel?: ModelQueueModel | null,
): ModelLiveState {
  const now = health.generated_at;
  const worker = health.this_worker;
  const waiting = model.ready + model.backing_off;

  if (model.effective_concurrency === 0 && waiting > 0) {
    return {
      kind: 'stopped',
      label: 'Stopped',
      detail: 'Its batch limit is 0 (Settings → Batch concurrency)',
      tone: 'blocked',
      link: { href: BATCH_SETTINGS_PATH, label: 'Batch concurrency' },
    };
  }
  if (
    health.yield_to_interactive &&
    health.interactive_reserve >= model.effective_concurrency &&
    waiting > 0
  ) {
    // Each worker's cap is the limit less the reserve: never above 0.
    return {
      kind: 'reserved',
      label: 'Stopped',
      detail: `The interactive reserve (${countText(health.interactive_reserve, 'slot', 'slots')}) is at least its batch limit (${n(model.effective_concurrency)}), so no batch slot is ever free`,
      help: 'Batch work keeps the interactive reserve free on every model. Lower it, or raise this model’s batch limit, under Settings → Batches.',
      tone: 'blocked',
      link: { href: BATCH_SETTINGS_PATH, label: 'Batch settings' },
    };
  }
  if (model.lab_paused && waiting > 0) {
    return {
      kind: 'lab_off',
      label: 'Waiting for lab machines',
      detail:
        'It runs batch work only on lab machines, and every one that serves it is switched off for batch work',
      tone: 'blocked',
      link: { href: LAB_MACHINES_PATH, label: 'Lab machines' },
    };
  }

  const hold = worker?.model_holds.find((entry) => entry.model_id === model.model_id);
  const capacityWait = worker?.models_waiting_for_capacity.find(
    (entry) => entry.model_id === model.model_id,
  );
  const probing = worker?.probing?.includes(model.model_id) ?? false;
  // Errors after a GPU wait end it as surely as a success would: the wait and
  // the probe stay noted until a request succeeds, the errors are what hold it.
  if (hold?.reason === 'failures') {
    const errors = countText(worker?.cooldown_failures ?? 0, 'error', 'errors');
    const afterWait = capacityWait
      ? ` after ${spanText(now - capacityWait.since)} waiting for a GPU`
      : '';
    return {
      kind: 'error_pause',
      label: 'Paused after errors',
      detail: `${errors} in a row${afterWait}; tries again ${untilText(hold.until, now)}`,
      help: 'After this many errors in a row the batch worker pauses the model, so a failing upstream does not fail every request. “See the errors” lists them in the Request log.',
      tone: 'blocked',
      next: hold.until,
      link: { href: batchModelErrorsHref(model.model_id), label: 'See the errors' },
    };
  }
  // A queued hold is current. A wait or a probe alone may not be: the probe's
  // cap of one counts the whole deployment, so another gateway process may
  // serve the model at full while this one still waits for its probe's turn.
  // More than the one probe running means the model serves.
  const queuedHold = hold?.reason === 'queued';
  if (queuedHold || ((capacityWait || probing) && model.running <= 1)) {
    // The hold comes first: the worker probes again only once it is over.
    const next = queuedHold ? hold.until : undefined;
    const lab = model.lab_routes === true;
    const job = queueModel ? gpuJobState(queueModel, now) : null;
    const timing = [
      capacityWait && `Waiting ${forText(capacityWait.since, now)}.`,
      next !== undefined
        ? `Checks again ${untilText(next, now)}.`
        : probing && 'Checking whether it is up.',
    ].filter(Boolean);
    return {
      kind: 'gpu_wait',
      label: 'Waiting for a GPU',
      detail: [`${gpuWaitCause(job, lab, false)}.`, ...timing].join(' '),
      help: lab && !queueModel ? LAB_WAIT_HELP : GPU_WAIT_HELP,
      tone: 'waiting',
      since: capacityWait?.since,
      next,
      // Its GPU job, if any, is on Models; a lab machine's engine is not.
      ...(lab ? { link: { href: LAB_MACHINES_PATH, label: 'Lab machines' } } : {}),
    };
  }
  if (model.running > 0) {
    return {
      kind: 'running',
      label: 'Running',
      detail: `${n(model.running)} of ${n(model.effective_concurrency)} batch slots in use${
        model.ready > 0 ? `, ${countText(model.ready, 'request', 'requests')} waiting` : ''
      }`,
      tone: 'running',
    };
  }
  if (model.ready > 0 && model.room === 0) {
    // Nothing of it runs, so interactive traffic, and the reserve kept for
    // it, take every slot of its limit.
    const reserve = health.interactive_reserve;
    return {
      kind: 'full',
      label: 'Waiting for a free slot',
      detail: health.yield_to_interactive
        ? `Interactive traffic takes its ${countText(model.effective_concurrency, 'batch slot', 'batch slots')}: ${countText(model.interactive, 'interactive request', 'interactive requests')} in flight${
            reserve > 0 ? ` + ${n(reserve)} kept free for interactive traffic` : ''
          }`
        : `All ${n(model.effective_concurrency)} batch slots are in use`,
      help:
        health.yield_to_interactive && reserve > 0
          ? `Batch work gives way to interactive traffic and keeps ${countText(reserve, 'slot', 'slots')} free for it.`
          : undefined,
      tone: 'waiting',
    };
  }
  if (model.backing_off > 0 && model.ready === 0) {
    // Backing off also covers short waits for an owner's limit, which are no error.
    return {
      kind: 'retrying',
      label: model.retrying > 0 ? 'Retrying after errors' : 'Waiting to try again',
      detail:
        model.next_retry_at !== null
          ? `next try ${untilText(model.next_retry_at, now)}`
          : undefined,
      tone: 'waiting',
      next: model.next_retry_at ?? undefined,
    };
  }
  if (model.paused > 0 && model.ready === 0) {
    // One reason across the deployment is this model's too; else each
    // batch's Details give its own.
    const reasons = new Set(health.paused.map((entry) => entry.reason));
    const [only] = reasons;
    const why =
      reasons.size === 1 && only !== 'other'
        ? `: ${reasonClause(only)}`
        : ' (a spent quota or budget, their plan or a suspended organization)';
    return {
      kind: 'owner_paused',
      label: 'Paused for its owners',
      detail:
        model.paused === 1
          ? `1 request in a batch paused for its owner${why}`
          : `${n(model.paused)} requests in batches paused for their owners${why}`,
      tone: 'neutral',
    };
  }
  if (model.ready > 0) {
    const limits = roleLimitsText(health.role_concurrency);
    return {
      kind: 'starting',
      label: 'Starting',
      detail:
        'Requests start at the next claim, except those of owners the worker holds at their plan’s or project’s limit, or their budget',
      help: limits
        ? `Each gateway process runs at most an owner’s plan quota of their batch requests at a time (${limits}), or their project’s cap when it is lower.`
        : undefined,
      tone: 'waiting',
    };
  }
  if (model.stalled > 0) {
    return {
      kind: 'restarting',
      label: 'Restarting',
      detail: stalledText(model.stalled),
      tone: 'waiting',
    };
  }
  if (model.held > 0) {
    return {
      kind: 'held',
      label: 'Not runnable',
      detail: 'In batches being prepared, cancelled or past their window',
      tone: 'neutral',
    };
  }
  return { kind: 'idle', label: 'Idle', tone: 'neutral' };
}

// -- a batch's state --------------------------------------------------------------

export type BatchLiveKind =
  | 'completed'
  | 'completed_with_failures'
  | 'failed'
  | 'expired'
  | 'cancelled'
  | 'checking_file'
  | 'writing_results'
  | 'cancelling'
  | 'paused'
  | 'running'
  | 'restarting'
  | 'finishing'
  | 'waiting'
  | 'in_progress';

/**
 * How the Batches page groups open batches, in its order and its summary
 * ("5 running, 6 waiting, 1 paused"); `other` is the rest, finished ones too.
 */
export type BatchLiveGroup = 'running' | 'waiting' | 'paused' | 'other';

export interface BatchLiveState {
  kind: BatchLiveKind;
  label: string;
  detail?: string;
  help?: string;
  tone: LiveTone;
  /** It will not change again. */
  finished: boolean;
  group: BatchLiveGroup;
  /** A waiting batch: the model it waits on, and that model's state, when known. */
  model?: string;
  modelState?: ModelLiveState;
  /** When it is next looked at again: the pause's end, the next try. */
  next?: number;
  link?: LiveLink;
}

function finishedState(batch: ConsoleBatch): BatchLiveState | null {
  const { total, failed } = batch.request_counts;
  const done = { finished: true, group: 'other' } as const;
  switch (batch.status) {
    case 'completed':
      return failed > 0
        ? {
            ...done,
            kind: 'completed_with_failures',
            label: 'Completed with failures',
            detail: `${n(failed)} of ${countText(total, 'request', 'requests')} failed`,
            tone: 'blocked',
          }
        : { ...done, kind: 'completed', label: 'Completed', tone: 'neutral' };
    case 'failed': {
      const invalid = batch.validation_error?.data?.find((entry) => entry.message);
      const reason =
        batch.error?.message ||
        (invalid?.message
          ? invalid.line != null
            ? `Line ${invalid.line}: ${invalid.message}`
            : invalid.message
          : undefined);
      return { ...done, kind: 'failed', label: 'Failed', detail: reason, tone: 'blocked' };
    }
    case 'expired':
      return {
        ...done,
        kind: 'expired',
        label: 'Expired',
        detail:
          batch.expired > 0
            ? `Its window closed with ${countText(batch.expired, 'request', 'requests')} not run`
            : 'Its window closed',
        tone: 'blocked',
      };
    case 'cancelled':
      return { ...done, kind: 'cancelled', label: 'Cancelled', tone: 'neutral' };
    default:
      return null;
  }
}

/** The kinds of model state that keep every request of the model waiting. */
const MODEL_BLOCKS = new Set<ModelLiveKind>([
  'stopped',
  'reserved',
  'lab_off',
  'gpu_wait',
  'error_pause',
]);

/** A blocking model state in a batch's words, after the model's name. */
function blockedText(
  state: ModelLiveState,
  row: BatchHealthModel,
  queueModel: ModelQueueModel | null,
  health: BatchHealth,
  now: number,
): string {
  switch (state.kind) {
    case 'stopped':
      return 'its batch limit is 0 (Settings → Batch concurrency)';
    case 'reserved':
      return `the interactive reserve (${n(health.interactive_reserve)}) is at least its batch limit (${n(row.effective_concurrency)})`;
    case 'lab_off':
      return 'every lab machine that serves it is switched off for batch work';
    case 'gpu_wait': {
      const job = queueModel ? gpuJobState(queueModel, now) : null;
      const cause = gpuWaitCause(job, row.lab_routes === true, true);
      // A serving job's wait is the time since its upstream last queued it.
      return state.since !== undefined && job?.kind !== 'serving'
        ? `${cause} · ${forText(state.since, now)}`
        : cause;
    }
    default:
      return `${countText(health.this_worker?.cooldown_failures ?? 0, 'error', 'errors')} in a row; tries again ${untilText(state.next ?? now, now)}`;
  }
}

/**
 * What the Batches page knows of an open batch beyond the batch itself:
 * `queue`, the on-demand GPU host's jobs, when read.
 */
export interface BatchLiveContext {
  queue?: ModelQueue | null;
}

/** One of a batch's models, its state and how many of the batch's requests wait on it. */
interface WaitingModel {
  row: BatchHealthModel;
  queueModel: ModelQueueModel | null;
  state: ModelLiveState;
  /** The batch's queued requests of the model; 0 when the gateway does not say. */
  queued: number;
}

/** A batch's wait while the worker holds its owner, in words. */
function ownerHoldText(
  hold: BatchOwnerHold,
  health: BatchHealth | null,
): { label: string; detail: string; help: string } {
  const here = 'in this gateway process';
  const running = countText(hold.running, 'batch request', 'batch requests');
  const limits = health ? roleLimitsText(health.role_concurrency) : null;
  const limitHelp = `Each gateway process runs at most an owner’s plan quota of their batch requests at a time${
    limits ? ` (${limits})` : ''
  }, or their project’s cap when it is lower. A project’s slots are shared with its interactive requests.`;
  switch (hold.reason) {
    case 'plan':
    case 'project':
      return {
        label: 'Waiting for its owner’s limit',
        detail: `Its owner runs ${running} ${here}, as many as their ${hold.reason} allows${
          hold.limit !== null ? ` (${n(hold.limit)})` : ''
        }; this batch starts as those end`,
        help: limitHelp,
      };
    case 'project_busy':
      return {
        label: 'Waiting for its owner’s limit',
        detail: `Its owner’s project has no request slot free${
          hold.limit !== null ? ` (it allows ${n(hold.limit)} at once)` : ''
        }: ${
          hold.running > 0
            ? `its owner runs ${running} ${here}, and its interactive requests and other members take the rest`
            : 'its interactive requests and other members use them'
        }; this batch starts as one frees`,
        help: limitHelp,
      };
    default:
      return {
        label: 'Waiting for its owner’s budget',
        detail:
          'What its owner’s running requests may still cost fills their quota or budget; this batch starts as those end',
        help: 'Each request is admitted against its owner’s quotas and budgets together with what their running requests may still cost. Once those end and their cost is known, the next one starts.',
      };
  }
}

/** Why an open batch with nothing running waits: the state of its models, or its own delays. */
function waitingState(
  batch: ConsoleBatch,
  activity: NonNullable<ConsoleBatch['activity']>,
  health: BatchHealth | null,
  now: number,
  context: BatchLiveContext,
): BatchLiveState {
  const base = { kind: 'waiting', finished: false, group: 'waiting' } as const;
  // Only the models it still has requests waiting on speak for it; a gateway
  // that does not count them by model leaves every model of the batch.
  const counts = activity.models;
  const waitingOn = counts ? batch.models.filter((id) => (counts[id]?.queued ?? 0) > 0) : [];
  const models: WaitingModel[] = [];
  for (const id of waitingOn.length ? waitingOn : batch.models) {
    const row = health?.models.find((entry) => entry.model_id === id);
    if (!row || !health) continue;
    const queueModel = queueModelFor(context.queue, id);
    const state = modelLiveState(row, health, queueModel);
    models.push({ row, queueModel, state, queued: counts?.[id]?.queued ?? 0 });
  }
  // The most of its requests first; on a tie, the first of the batch's own.
  const most = (list: WaitingModel[]) =>
    list.reduce<WaitingModel | undefined>(
      (best, entry) => (!best || entry.queued > best.queued ? entry : best),
      undefined,
    );

  const blocked = models.filter((entry) => MODEL_BLOCKS.has(entry.state.kind));
  const cause = most(blocked);
  if (cause && health) {
    const { row, state } = cause;
    const others = blocked.length - 1;
    return {
      ...base,
      label: state.label,
      detail: `${row.model_id}: ${blockedText(state, row, cause.queueModel, health, now)}${
        others > 0
          ? `; ${others === 1 ? '1 other model is' : `${n(others)} other models are`} blocked too`
          : ''
      }`,
      help: state.help,
      tone: state.tone === 'blocked' ? 'blocked' : 'waiting',
      model: row.model_id,
      modelState: state,
      next: state.next,
      // The model's own link. After errors, that is its errors in every batch:
      // the errors in a row that pause it count every batch's requests, so
      // this batch's own may be none of them.
      link: state.link,
    };
  }
  // Its requests all wait out a delay of their own, whatever the model does.
  if (activity.queued > 0 && activity.deferred >= activity.queued) {
    return {
      ...base,
      label: 'Retrying',
      detail:
        activity.next_attempt_at !== null
          ? `next try ${untilText(activity.next_attempt_at, now)}`
          : undefined,
      help: 'Each of its requests waits out a delay before its next try: after an error, or a short wait for its owner’s limit.',
      tone: 'waiting',
      next: activity.next_attempt_at ?? undefined,
    };
  }
  const speaker = most(models);
  const facts = speaker ? { model: speaker.row.model_id, modelState: speaker.state } : {};
  // The worker holds its owner (their plan's quota, their project's cap, what
  // their running requests may cost): it claims none of this batch's
  // requests, room or not.
  const hold = health?.this_worker?.owner_holds?.find((entry) => entry.user_id === batch.user_id);
  if (hold && batch.user_id && activity.queued > activity.deferred) {
    return { ...base, ...facts, ...ownerHoldText(hold, health), tone: 'waiting' };
  }
  if (speaker && health) {
    // The model runs or has room; this batch's requests are next in line.
    const { row, state } = speaker;
    const named = (text: string) => `${row.model_id}: ${text}`;
    if (row.room === 0) {
      const reserve = health.interactive_reserve;
      return {
        ...base,
        ...facts,
        label: 'Waiting for a free slot',
        // With nothing of the model running, interactive traffic takes its slots.
        detail:
          row.running > 0 || state.kind !== 'full' || !health.yield_to_interactive
            ? named(`all ${n(row.effective_concurrency)} batch slots are in use`)
            : named(
                `interactive traffic takes all ${n(row.effective_concurrency)} batch slots${
                  reserve > 0 ? `, ${n(reserve)} of them kept free for it` : ''
                }`,
              ),
        tone: 'waiting',
      };
    }
    return {
      ...base,
      ...facts,
      label: 'Waiting to start',
      detail: named('has free batch slots; its requests start at the next claim'),
      tone: 'waiting',
    };
  }
  return { ...base, label: 'Waiting to start', tone: 'waiting' };
}

/**
 * Where one batch of the administrators' list stands now: finished and how,
 * or, while open, whether its requests really run, and if not, why they wait
 * (the state of its models, from `health`). `now` is epoch seconds.
 * `context` says what the page knows beyond the batch (`BatchLiveContext`);
 * a finished batch needs none.
 */
export function batchLiveState(
  batch: ConsoleBatch,
  health: BatchHealth | null,
  now: number,
  context: BatchLiveContext = {},
): BatchLiveState {
  const finished = finishedState(batch);
  if (finished) return finished;
  const open = { finished: false } as const;
  const activity = batch.activity;

  if (batch.status === 'validating' && batch.phase === 'validating') {
    return {
      ...open,
      kind: 'checking_file',
      label: 'Checking its file',
      tone: 'waiting',
      group: 'waiting',
    };
  }
  if (batch.status === 'finalizing') {
    return {
      ...open,
      kind: 'writing_results',
      label: 'Writing results',
      tone: 'running',
      group: 'running',
    };
  }
  if (batch.status === 'cancelling') {
    return {
      ...open,
      kind: 'cancelling',
      label: 'Cancelling',
      detail: activity?.running
        ? `${countText(activity.running, 'request', 'requests')} still running`
        : undefined,
      tone: 'neutral',
      group: 'other',
    };
  }
  if (batch.paused_until != null && batch.paused_until > now) {
    const reason = batch.paused_reason ?? 'other';
    const again = untilText(batch.paused_until, now);
    return {
      ...open,
      kind: 'paused',
      label: 'Paused',
      detail:
        reason === 'other'
          ? `Checked again ${again}`
          : `${pauseReasonText(reason)}; checked again ${again}`,
      tone: 'neutral',
      group: 'paused',
      next: batch.paused_until,
    };
  }
  if (!activity) {
    // A gateway older than per-batch activity cannot tell running from waiting.
    return { ...open, kind: 'in_progress', label: 'In progress', tone: 'neutral', group: 'other' };
  }
  if (activity.running > 0) {
    return {
      ...open,
      kind: 'running',
      label: 'Running',
      detail: `${countText(activity.running, 'request', 'requests')} running now${
        activity.queued > 0 ? `, ${n(activity.queued)} waiting` : ''
      }`,
      tone: 'running',
      group: 'running',
    };
  }
  if (activity.stalled > 0) {
    return {
      ...open,
      kind: 'restarting',
      label: 'Restarting',
      detail: stalledText(activity.stalled),
      tone: 'waiting',
      group: 'waiting',
    };
  }
  if (activity.queued === 0) {
    return {
      ...open,
      kind: 'finishing',
      label: 'Finishing',
      detail: 'Every request has ended; its results are written next',
      tone: 'running',
      group: 'running',
    };
  }
  return waitingState(batch, activity, health, now, context);
}

// -- the section banner -----------------------------------------------------------

export interface BatchProblem {
  kind: 'disabled' | 'no_worker' | 'shared_load' | 'stalled' | 'draining' | 'several_workers';
  /** `note`: worth knowing, nothing to fix. */
  tone: 'error' | 'warning' | 'note';
  text: string;
  link?: LiveLink;
}

/** The batch workers that sent a heartbeat lately: one per gateway process running batch work. */
export function liveWorkerCount(health: BatchHealth): number {
  return health.workers.filter((worker) => worker.seen_at !== null).length;
}

/**
 * What keeps batch work from running anywhere in the deployment, most serious
 * first, for the one banner above the Batches pages. A model's own waits (a
 * zero limit, a GPU wait, errors) are model states, not banner items.
 */
export function batchProblems(health: BatchHealth): BatchProblem[] {
  const problems: BatchProblem[] = [];
  const worker = health.this_worker;
  const workers = liveWorkerCount(health);
  if (!health.enabled) {
    problems.push({
      kind: 'disabled',
      tone: 'warning',
      text: 'Batch processing is off. No batch request starts, and the batch API answers 404. Turn it on in Settings.',
      link: { href: `${BATCH_SETTINGS_PATH}#BATCH_ENABLED`, label: 'Open Settings' },
    });
  }
  if (!worker?.running) {
    // The answering process's worker is out; another process's may still run batch work.
    const othersRun = health.workers.some(
      (entry) => entry.seen_at !== null && entry.worker_id !== worker?.worker_id,
    );
    problems.push({
      kind: 'no_worker',
      tone: 'error',
      text: othersRun
        ? 'The batch worker of the gateway process that answered is not running; another process still runs batch work. Check the gateway log.'
        : 'The batch worker is not running, so no batch request starts. Check the gateway log.',
    });
  }
  if (worker?.shared_load_unavailable) {
    problems.push({
      kind: 'shared_load',
      tone: 'error',
      text: 'The batch worker cannot read interactive load from the database, so it starts nothing until it can. Check the database.',
    });
  }
  const stalled = health.models.reduce((total, model) => total + model.stalled, 0);
  if (stalled > 0) {
    problems.push({
      kind: 'stalled',
      tone: 'warning',
      text:
        stalled === 1
          ? '1 request was left running by a gateway process that stopped. It restarts automatically; if it was already sent, its cost is unknown.'
          : `${n(stalled)} requests were left running by a gateway process that stopped. They restart automatically; the cost of any already sent is unknown.`,
    });
  }
  if (worker?.draining) {
    problems.push({
      kind: 'draining',
      tone: 'note',
      text: 'The batch worker is handing over to a new release; the new gateway process takes the work.',
    });
  }
  if (workers > 1) {
    problems.push({
      kind: 'several_workers',
      tone: 'note',
      text: `${n(workers)} gateway processes run batch work; GPU waits, error pauses and owners held at their limit or budget are those of the process that answered.`,
    });
  }
  return problems;
}
