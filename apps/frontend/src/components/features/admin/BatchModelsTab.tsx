'use client';

import Link from 'next/link';
import { useCallback, useEffect, useRef, useState, type ReactNode } from 'react';

import {
  AdminEmptyState,
  AdminLoading,
  AdminNotice,
  AdminSection,
} from '@/components/features/admin/AdminPrimitives';
import {
  BUTTON_SECONDARY,
  PANEL,
  PILL,
  TABLE_CELL,
  COLUMN_HEAD_CELL,
} from '@/components/features/admin/adminStyles';
import {
  MODEL_QUEUE_REFRESH_MS,
  useBatchHealth,
  useNowSeconds,
} from '@/components/features/admin/batchHealthContext';
import {
  agoText,
  countText,
  exactText,
  relativeTime,
  untilText,
} from '@/components/features/admin/batchHealthText';
import {
  LIVE_TONE_PILL,
  liveWorkerCount,
  modelLiveState,
  queueModelFor,
  type GpuJobState,
  type LiveTone,
} from '@/components/features/admin/batchLiveState';
import {
  failedNodeText,
  gpuJobRows,
  hostPolicyText,
  jobTitle,
  sortModelRows,
  waitingCell,
  type GpuJobRow,
  type ModelRow,
} from '@/components/features/admin/batchModelsView';
import { BATCH_SETTINGS_PATH } from '@/components/features/admin/batchRoutes';
import { getModelQueue, type BatchHealth, type ModelQueue } from '@/lib/api/batches';
import { getErrorMessage } from '@/lib/utils/errors';

/** The setting that points the gateway at an on-demand GPU host; the link opens the Advanced section it sits in. */
const QUEUE_SETTING_HREF = '/dashboard/admin/settings?tab=providers#MODEL_QUEUE_STATUS_URL';

const n = (value: number) => value.toLocaleString('en-US');

function Sub({
  children,
  title,
  warn = false,
}: {
  children: ReactNode;
  title?: string;
  warn?: boolean;
}) {
  return (
    <span
      className={`block text-[11px] ${warn ? 'text-amber-700' : 'text-gray-500'}`}
      title={title}
    >
      {children}
    </span>
  );
}

function StatePill({
  tone,
  title,
  children,
}: {
  tone: LiveTone;
  title?: string;
  children: ReactNode;
}) {
  return (
    <span className={`${PILL} whitespace-nowrap ${LIVE_TONE_PILL[tone]}`} title={title}>
      {children}
    </span>
  );
}

function Updated({ at, now }: { at: number; now: number }) {
  return (
    <span className="text-[11px] text-gray-500" title={exactText(at)}>
      Updated {agoText(at, now)}
    </span>
  );
}

// -- models with batch work -------------------------------------------------------

function ModelTableRow({ row, health }: { row: ModelRow; health: BatchHealth }) {
  const { model, state } = row;
  const waiting = waitingCell(model, state, health.generated_at);
  const worker = health.this_worker;
  // A model paused after errors counts again from zero; the pause says enough.
  const held = worker?.model_holds.some((hold) => hold.model_id === model.model_id);
  const streak = held ? 0 : (worker?.failure_streaks[model.model_id] ?? 0);
  const limit = worker?.cooldown_failures ?? 0;
  return (
    <tr data-testid={`model-${model.model_id}`}>
      <td className={`${TABLE_CELL} font-mono text-[12px] text-gray-900`}>{model.model_id}</td>
      <td className={`${TABLE_CELL} min-w-[260px] max-w-xl`}>
        <StatePill tone={state.tone} title={state.help}>
          {state.label}
        </StatePill>
        {/* A running model's detail repeats its Running and Waiting cells. */}
        {state.detail && state.kind !== 'running' && <Sub>{state.detail}</Sub>}
        {state.link && (
          <Link
            href={state.link.href}
            prefetch={false}
            className="mt-0.5 inline-block text-[11px] font-medium text-gray-700 underline underline-offset-2"
          >
            {state.link.label} →
          </Link>
        )}
        {streak > 0 && (
          <Sub
            warn
            title={`After ${countText(limit, 'error', 'errors')} in a row the batch worker pauses the model.`}
          >
            {countText(streak, 'error', 'errors')} in a row
            {limit > 0 ? `; pauses at ${n(limit)}` : ''}
          </Sub>
        )}
      </td>
      <td className={`${TABLE_CELL} whitespace-nowrap`}>
        {n(model.running)} of{' '}
        <span
          className={model.max_concurrency !== null ? 'underline decoration-dotted' : undefined}
          title={
            model.max_concurrency !== null
              ? `Limit set for this model; the default is ${n(health.default_concurrency)}`
              : 'The default batch limit'
          }
        >
          {n(model.effective_concurrency)}
        </span>{' '}
        slots
      </td>
      <td className={`${TABLE_CELL} whitespace-nowrap`}>
        {waiting.total > 0 ? (
          countText(waiting.total, 'request', 'requests')
        ) : (
          <span className="text-gray-500">—</span>
        )}
        {waiting.notes.map((note) => (
          <Sub key={note.text} title={note.title}>
            {note.text}
          </Sub>
        ))}
      </td>
    </tr>
  );
}

function ModelsTable({ health, queue }: { health: BatchHealth; queue: ModelQueue | null }) {
  const rows = sortModelRows(
    health.models.map((model) => ({
      model,
      state: modelLiveState(model, health, queueModelFor(queue, model.model_id)),
    })),
  );
  if (rows.length === 0) {
    return <AdminEmptyState title="No batch request is waiting or running." />;
  }
  // How a GPU wait works, once per kind: a lab model's differs from an on-demand one's.
  const gpuWaitHelps = [
    ...new Set(
      rows.flatMap((row) =>
        row.state.kind === 'gpu_wait' && row.state.help ? [row.state.help] : [],
      ),
    ),
  ];
  const full = rows.some((row) => row.state.kind === 'full');
  return (
    <div className="space-y-2">
      <div className={`${PANEL} relative overflow-x-auto`}>
        <table className="min-w-full divide-y divide-gray-200">
          <thead>
            <tr>
              <th className={COLUMN_HEAD_CELL}>Model</th>
              <th className={COLUMN_HEAD_CELL}>State</th>
              <th className={COLUMN_HEAD_CELL}>Running</th>
              <th className={COLUMN_HEAD_CELL}>Waiting</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-gray-100">
            {rows.map((row) => (
              <ModelTableRow key={row.model.model_id} row={row} health={health} />
            ))}
          </tbody>
        </table>
      </div>
      {gpuWaitHelps.map((help) => (
        <p key={help} className="text-[12px] text-gray-500">
          {help}
        </p>
      ))}
      {full && (
        <p className="text-[12px] text-gray-500">
          Batch limits are set in{' '}
          <Link href={BATCH_SETTINGS_PATH} prefetch={false} className="underline">
            Settings → Batch concurrency
          </Link>
          .
        </p>
      )}
    </div>
  );
}

// -- the on-demand GPU host -------------------------------------------------------

interface QueueState {
  /** The last answer; kept when a later read fails. */
  queue: ModelQueue | null;
  error: string | null;
  loading: boolean;
  /** When the last answer arrived, epoch seconds by this browser's clock. */
  readAt: number | null;
  load: () => Promise<void>;
}

/**
 * Reads the GPU host's jobs every minute while the page is visible, and at
 * once on coming back to it after longer, as the section's health read does.
 * A late answer to an earlier read is dropped.
 */
function useModelQueue(): QueueState {
  const [queue, setQueue] = useState<ModelQueue | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [readAt, setReadAt] = useState<number | null>(null);
  const generation = useRef(0);
  const askedAt = useRef(0);

  const load = useCallback(async () => {
    const mine = ++generation.current;
    askedAt.current = Date.now();
    setLoading(true);
    try {
      const next = await getModelQueue();
      if (mine !== generation.current) return;
      setQueue(next);
      setError(null);
      setReadAt(Date.now() / 1000);
    } catch (err) {
      if (mine === generation.current) setError(getErrorMessage(err));
    } finally {
      if (mine === generation.current) setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
    const timer = setInterval(() => {
      if (document.visibilityState !== 'hidden') void load();
    }, MODEL_QUEUE_REFRESH_MS);
    const onVisible = () => {
      if (
        document.visibilityState !== 'hidden' &&
        Date.now() - askedAt.current >= MODEL_QUEUE_REFRESH_MS
      ) {
        void load();
      }
    };
    document.addEventListener('visibilitychange', onVisible);
    return () => {
      clearInterval(timer);
      document.removeEventListener('visibilitychange', onVisible);
      // An answer arriving after the page is gone is dropped.
      generation.current += 1;
    };
  }, [load]);

  return { queue, error, loading, readAt, load };
}

const JOB_TONE: Record<GpuJobState['kind'], LiveTone> = {
  pending: 'waiting',
  starting: 'waiting',
  serving: 'running',
  none: 'neutral',
};

function EstimatedStart({ job, now }: { job: GpuJobState; now: number }) {
  if (job.kind !== 'pending') return <span className="text-gray-500">—</span>;
  if (job.expectedStart == null) {
    return (
      <span className="text-gray-500" title="The scheduler gives no start estimate for it yet.">
        no estimate
      </span>
    );
  }
  return (
    <span title={`The scheduler’s estimate: ${exactText(job.expectedStart)}`}>
      {untilText(job.expectedStart, now)}
    </span>
  );
}

function GpuJobTableRow({ row, now }: { row: GpuJobRow; now: number }) {
  const { model, job, successor } = row;
  const since = job.since !== undefined ? relativeTime(job.since, now) : null;
  const routed = model.gateway_models.length > 0;
  return (
    <tr data-testid={`gpu-job-${model.model}`}>
      <td className={TABLE_CELL}>
        <span className="font-medium text-gray-900">{model.model}</span>
        {routed ? (
          <span className="block font-mono text-[11px] text-gray-500">
            {model.gateway_models.join(', ')}
          </span>
        ) : (
          <Sub title="No route of this gateway sends this model to this host.">
            no gateway route
          </Sub>
        )}
      </td>
      <td className={`${TABLE_CELL} min-w-[200px]`}>
        <StatePill tone={JOB_TONE[job.kind]} title={job.job ? jobTitle(job.job) : job.raw}>
          {job.label}
        </StatePill>
        {job.detail && <Sub>{job.detail}</Sub>}
        {successor && <Sub title={jobTitle(successor)}>next job takes over at walltime</Sub>}
      </td>
      <td className={`${TABLE_CELL} whitespace-nowrap`}>
        {since ? (
          <span title={`${job.kind === 'pending' ? 'Submitted' : 'Started'} ${since.title}`}>
            {since.text}
          </span>
        ) : (
          <span className="text-gray-500">—</span>
        )}
      </td>
      <td className={`${TABLE_CELL} whitespace-nowrap`}>
        <EstimatedStart job={job} now={now} />
      </td>
      <td className={`${TABLE_CELL} whitespace-nowrap`}>
        {/* An unrouted model's requests cannot be counted: none of this gateway's go there. */}
        {!routed || model.batch_queued === null ? (
          <span
            className="text-gray-500"
            title={routed ? 'Not known: the gateway could not count them.' : undefined}
          >
            —
          </span>
        ) : (
          <span className={model.batch_queued > 0 ? 'font-medium text-gray-900' : undefined}>
            {n(model.batch_queued)}
          </span>
        )}
      </td>
    </tr>
  );
}

function HowModelsStart({ queue, now }: { queue: ModelQueue; now: number }) {
  const policy = hostPolicyText(queue.policy);
  return (
    <details className="text-[12px] text-gray-500">
      <summary className="cursor-pointer select-none font-medium text-gray-600">
        How on-demand models start
      </summary>
      <div className="mt-1 max-w-3xl space-y-1 leading-relaxed">
        <p>
          A model on this host runs only while a job
          {queue.scheduler ? ` of its ${queue.scheduler} scheduler` : ''} holds a GPU for it. The
          first request for a model without a job submits one, and the model’s requests wait until
          the job serves. Batch requests wait without failing or being charged.
        </p>
        {policy && <p>{policy}</p>}
        <p>
          {queue.refreshed_at !== null ? (
            <span title={exactText(queue.refreshed_at)}>
              The host last read its scheduler’s queue {agoText(queue.refreshed_at, now)}; it reads
              it only while some model has a job or requests.
            </span>
          ) : (
            'The host has not read its scheduler’s queue since it started: no job has been asked for.'
          )}
        </p>
      </div>
    </details>
  );
}

function GpuJobs({ state, now }: { state: QueueState; now: number }) {
  const { queue, error, readAt } = state;
  if (!queue) {
    return (
      <AdminSection title="On-demand GPU jobs">
        {error ? (
          <AdminNotice tone="error">{error}</AdminNotice>
        ) : (
          <AdminLoading size="sm" label="Loading the GPU host’s jobs" />
        )}
      </AdminSection>
    );
  }
  const notice = error && (
    <div className="mb-3">
      <AdminNotice tone="error">
        {readAt !== null
          ? `Could not read the GPU host’s jobs again (${error}); showing them as of ${agoText(readAt, now)}.`
          : error}
      </AdminNotice>
    </div>
  );
  if (!queue.configured) {
    return (
      <div>
        {notice}
        <p className="text-[12px] text-gray-500">
          No on-demand GPU host is configured (
          <code className="rounded bg-gray-100 px-1 py-0.5 font-mono text-[11px] text-gray-700">
            MODEL_QUEUE_STATUS_URL
          </code>
          ). Set it under{' '}
          <Link href={QUEUE_SETTING_HREF} prefetch={false} className="underline">
            Settings → Providers → Advanced settings
          </Link>{' '}
          to see its jobs here.
        </p>
      </div>
    );
  }
  // The host's times, measured against its own clock when it sends one.
  const at = queue.generated_at ?? readAt ?? now;
  const { rows, idle } = gpuJobRows(queue, at);
  return (
    <AdminSection
      title={`${queue.cluster || 'On-demand'} GPU jobs`}
      description="Models served from an on-demand GPU host: each runs only while its job holds a GPU."
      actions={readAt !== null && <Updated at={readAt} now={now} />}
    >
      {notice}
      {queue.error ? (
        <AdminNotice tone="error">{queue.error}</AdminNotice>
      ) : (
        <div className="space-y-3">
          {rows.length === 0 ? (
            <AdminEmptyState title="No GPU job is serving or waiting">
              Every model is idle: the next request for one submits its job.
            </AdminEmptyState>
          ) : (
            <div className={`${PANEL} relative overflow-x-auto`}>
              <table className="min-w-full divide-y divide-gray-200">
                <thead>
                  <tr>
                    <th className={COLUMN_HEAD_CELL}>Model</th>
                    <th className={COLUMN_HEAD_CELL}>GPU job</th>
                    <th className={COLUMN_HEAD_CELL}>Since</th>
                    <th className={COLUMN_HEAD_CELL}>Estimated start</th>
                    <th className={COLUMN_HEAD_CELL}>Batch requests waiting</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-gray-100">
                  {rows.map((row) => (
                    <GpuJobTableRow key={row.model.model} row={row} now={at} />
                  ))}
                </tbody>
              </table>
            </div>
          )}
          {rows.length > 0 && idle.length > 0 && (
            <details className="text-[12px] text-gray-500" data-testid="idle-models">
              <summary className="cursor-pointer select-none">
                {countText(idle.length, 'other model has', 'other models have')} no job
              </summary>
              <p className="mt-1">{idle.map((model) => model.model).join(', ')}</p>
            </details>
          )}
          {queue.failed_nodes.length > 0 && (
            <ul className="space-y-0.5 text-[12px]">
              {queue.failed_nodes.map((node) => {
                const line = failedNodeText(node, queue.models, at);
                return (
                  <li
                    key={node.node}
                    data-testid={`failed-${node.node}`}
                    title={line.title}
                    className={line.warn ? 'text-amber-800' : 'text-gray-500'}
                  >
                    {line.text}
                  </li>
                );
              })}
            </ul>
          )}
          <HowModelsStart queue={queue} now={at} />
        </div>
      )}
    </AdminSection>
  );
}

// -- the batch worker -------------------------------------------------------------

function WorkerLine({ health }: { health: BatchHealth }) {
  const now = health.generated_at;
  const own = health.this_worker;
  const status = !own?.running
    ? 'not running'
    : own.draining
      ? 'handing over to a new release'
      : 'running';
  // Processes matter only when several run batch work, or one left requests behind.
  const listed = liveWorkerCount(health) > 1 || health.workers.some((worker) => worker.stalled > 0);
  return (
    <div
      className="border-t border-gray-200 pt-3 text-[12px] text-gray-500"
      data-testid="batch-worker"
    >
      <p>
        <span className="font-medium text-gray-700">Batch worker:</span> {status}
      </p>
      {listed && (
        <ul className="mt-1 space-y-0.5">
          {health.workers.map((worker) => (
            <li key={worker.worker_id} data-testid={`worker-${worker.worker_id}`}>
              <span className="break-all font-mono text-[11px] text-gray-700">
                {worker.worker_id}
              </span>
              {own?.worker_id === worker.worker_id && ' (answered this page)'}
              {` · running ${countText(worker.running, 'request', 'requests')}`}
              {worker.stalled > 0 && (
                <span className="text-amber-700">
                  {` · ${countText(worker.stalled, 'request', 'requests')} left running when it stopped`}
                </span>
              )}
              {' · '}
              {worker.seen_at !== null ? (
                <span title={exactText(worker.seen_at)}>seen {agoText(worker.seen_at, now)}</span>
              ) : (
                <span className="text-amber-700">not seen lately</span>
              )}
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

/**
 * Admin → Batches → Models: for each model with batch work, whether it moves
 * and, if not, why; and where the on-demand GPU host's jobs stand, which is
 * what a model waiting for a GPU waits on. The section's health read drives
 * the models; the GPU host's jobs are read here, every minute.
 */
export function BatchModelsTab() {
  const { health, loading, refreshedAt, refresh } = useBatchHealth();
  const queueState = useModelQueue();
  const now = useNowSeconds();
  // The host's jobs explain a model's GPU wait only while they read cleanly.
  const queue = queueState.queue?.configured && !queueState.queue.error ? queueState.queue : null;
  const refreshing = loading || queueState.loading;
  const { load } = queueState;

  return (
    <div className="space-y-6">
      <AdminSection
        title="Models with batch work"
        description="Each model with batch requests waiting or running: whether its work moves, and if not, why."
        actions={
          <>
            {refreshedAt !== null && <Updated at={refreshedAt} now={now} />}
            <button
              type="button"
              className={BUTTON_SECONDARY}
              disabled={refreshing}
              aria-busy={refreshing || undefined}
              onClick={() => {
                void refresh();
                void load();
              }}
            >
              Refresh
            </button>
          </>
        }
      >
        {health ? (
          <ModelsTable health={health} queue={queue} />
        ) : loading ? (
          <AdminLoading size="sm" label="Loading the models’ batch work" />
        ) : (
          // The section banner says why the read failed.
          <p className="text-[12px] text-gray-500">
            Not known until the state of batch processing can be read.
          </p>
        )}
      </AdminSection>
      <GpuJobs state={queueState} now={now} />
      {health && <WorkerLine health={health} />}
    </div>
  );
}
