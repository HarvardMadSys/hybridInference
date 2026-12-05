'use client';

import { useCallback, useEffect, useRef, useState } from 'react';

import {
  AdminEmptyState,
  AdminLoading,
  AdminNotice,
  AdminSection,
} from '@/components/features/admin/AdminPrimitives';
import {
  BUTTON_SECONDARY,
  FIELD_LABEL,
  PANEL,
  PILL,
  TABLE_CELL,
  TABLE_HEAD_CELL,
} from '@/components/features/admin/adminStyles';
import {
  agoText,
  clockText,
  exactText,
  outcomeText,
  pauseReasonText,
  relativeText,
  spanText,
} from '@/components/features/admin/batchHealthText';
import { StatTile } from '@/components/features/admin/batchUsage';
import { getBatchHealth, type BatchHealth, type BatchHealthModel } from '@/lib/api/batches';
import { getErrorMessage } from '@/lib/utils/errors';

/** How often the section asks again while the page is visible. */
export const HEALTH_REFRESH_MS = 15_000;

type Tone = 'error' | 'warning';

export interface HealthProblem {
  tone: Tone;
  text: string;
}

function count(value: number, one: string, many: string): string {
  return `${value.toLocaleString('en-US')} ${value === 1 ? one : many}`;
}

function sum(models: BatchHealthModel[], key: keyof BatchHealthModel): number {
  return models.reduce((total, model) => total + Number(model[key] ?? 0), 0);
}

/** The roles' batch quotas in words: "free 8, pro 32". */
function roleQuotaText(quotas: Record<string, number>): string {
  const parts = Object.entries(quotas)
    .filter(([, quota]) => quota > 0)
    .map(([role, quota]) => `${role} ${quota}`);
  return parts.length ? parts.join(', ') : 'no role is capped';
}

/**
 * What keeps batch work from running, most serious first: a worker that is
 * off or cannot claim, leases that ran out, models stopped or held back.
 */
export function healthProblems(health: BatchHealth): HealthProblem[] {
  const problems: HealthProblem[] = [];
  const worker = health.this_worker;
  const ready = sum(health.models, 'ready');
  const stalled = sum(health.models, 'stalled');
  if (!health.enabled) {
    problems.push({
      tone: 'warning',
      text: 'Batch processing is turned off (BATCH_ENABLED): no batch request starts, and the batch API answers 404.',
    });
  }
  if (worker === null) {
    problems.push({
      tone: 'error',
      text: 'This gateway process has no batch worker (it failed to start; see the gateway log), so it runs no batch request.',
    });
  } else {
    if (!worker.running) {
      problems.push({
        tone: 'error',
        text: 'This process’s batch worker is not running: it starts no batch request (see the gateway log).',
      });
    }
    if (worker.shared_load_unavailable) {
      problems.push({
        tone: 'error',
        text: 'This process’s worker cannot read the interactive load the gateway processes publish, so it starts no batch request until it can. Check the database.',
      });
    }
    if (worker.draining) {
      problems.push({
        tone: 'warning',
        text: 'This process is handing its work over for a release: it starts no new batch request.',
      });
    }
  }
  const alive =
    Boolean(worker?.running) ||
    health.workers.some((entry) => entry.seen_at !== null || entry.running > 0);
  if (ready > 0 && !alive) {
    problems.push({
      tone: 'error',
      text: `${count(ready, 'request is', 'requests are')} ready, but no batch worker has been seen lately.`,
    });
  }
  if (stalled > 0) {
    problems.push({
      tone: 'warning',
      text: `${count(stalled, 'running request’s lease has', 'running requests’ leases have')} run out: the worker holding them stopped without handing them back. The next claim takes them back; an attempt already sent ends as abandoned, its cost unknown.`,
    });
  }
  for (const model of health.models) {
    if (model.effective_concurrency === 0 && model.ready + model.backing_off > 0) {
      problems.push({
        tone: 'warning',
        text: `Batch work on ${model.model_id} is stopped: its cap is 0 (Settings → Batch Concurrency).`,
      });
    }
  }
  for (const hold of worker?.model_holds ?? []) {
    problems.push({
      tone: 'warning',
      text:
        hold.reason === 'queued'
          ? `This process starts no ${hold.model_id} request until ${clockText(hold.until)}: its upstream is queuing requests for capacity.`
          : `This process starts no ${hold.model_id} request until ${clockText(hold.until)}: ${count(worker?.cooldown_failures ?? 0, 'attempt', 'attempts')} in a row failed.`,
    });
  }
  return problems;
}

/** Why a model's ready requests wait, or what it is doing when none do. */
export function modelState(
  model: BatchHealthModel,
  health: BatchHealth,
): { text: string; help?: string; warn?: boolean } {
  const hold = health.this_worker?.model_holds.find((entry) => entry.model_id === model.model_id);
  const waiting = model.ready > 0;
  if (model.effective_concurrency === 0 && model.ready + model.backing_off > 0) {
    return { text: 'Stopped: cap is 0', warn: true };
  }
  if (hold && waiting) {
    return {
      text: `Held here until ${clockText(hold.until)}`,
      help:
        hold.reason === 'queued'
          ? 'Its upstream is queuing requests for capacity.'
          : `${count(health.this_worker?.cooldown_failures ?? 0, 'attempt', 'attempts')} in a row failed here.`,
      warn: true,
    };
  }
  if (waiting && model.room === 0) {
    const interactive =
      health.yield_to_interactive && model.interactive > 0
        ? `, ${model.interactive.toLocaleString('en-US')} interactive in flight`
        : '';
    return {
      text: 'At capacity',
      help: `Cap ${model.effective_concurrency.toLocaleString('en-US')}${interactive}${
        health.yield_to_interactive && health.interactive_reserve > 0
          ? `, ${health.interactive_reserve} kept for interactive traffic`
          : ''
      }.`,
    };
  }
  if (waiting) {
    return {
      text: `Room for ${model.room.toLocaleString('en-US')} more`,
      help: `Ready requests start at the next claim, each owner’s only up to their role’s batch quota per worker (${roleQuotaText(
        health.role_concurrency,
      )}).`,
    };
  }
  if (model.running > 0) return { text: 'Running' };
  if (model.backing_off > 0) return { text: 'Waiting out retries' };
  if (model.paused > 0) return { text: 'Paused' };
  if (model.stalled > 0) return { text: 'Stalled', warn: true };
  if (model.held > 0) {
    return {
      text: 'Held',
      help: 'In batches that take no claims now: being prepared, cancelling, being deleted or past their window.',
    };
  }
  return { text: '—' };
}

function Sub({ children, warn = false }: { children: React.ReactNode; warn?: boolean }) {
  return (
    <span className={`block text-[11px] ${warn ? 'text-amber-700' : 'text-gray-500'}`}>
      {children}
    </span>
  );
}

function ModelsTable({ health }: { health: BatchHealth }) {
  const now = health.generated_at;
  const streaks = health.this_worker?.failure_streaks ?? {};
  return (
    <div className={`${PANEL} relative overflow-x-auto`}>
      <table className="min-w-full divide-y divide-gray-200">
        <thead>
          <tr>
            <th className={TABLE_HEAD_CELL}>Model</th>
            <th className={TABLE_HEAD_CELL}>Running / cap</th>
            <th className={TABLE_HEAD_CELL}>Ready</th>
            <th className={TABLE_HEAD_CELL}>Backing off</th>
            <th className={TABLE_HEAD_CELL}>Paused</th>
            <th className={TABLE_HEAD_CELL}>Retried</th>
            <th className={TABLE_HEAD_CELL}>Interactive</th>
            <th className={`${TABLE_HEAD_CELL} min-w-[180px]`}>State</th>
          </tr>
        </thead>
        <tbody className="divide-y divide-gray-100">
          {health.models.map((model) => {
            const state = modelState(model, health);
            // A model held back here starts its count again; the hold says enough.
            const held = health.this_worker?.model_holds.some(
              (hold) => hold.model_id === model.model_id,
            );
            const streak = held ? 0 : (streaks[model.model_id] ?? 0);
            return (
              <tr key={model.model_id} data-testid={`health-model-${model.model_id}`}>
                <td className={`${TABLE_CELL} font-mono text-[12px]`}>{model.model_id}</td>
                <td className={`${TABLE_CELL} whitespace-nowrap`}>
                  {model.running.toLocaleString('en-US')} /{' '}
                  <span
                    title={
                      model.max_concurrency === null
                        ? 'The default cap'
                        : `Set for this model; the default is ${health.default_concurrency}`
                    }
                  >
                    {model.effective_concurrency.toLocaleString('en-US')}
                    {model.max_concurrency !== null && '*'}
                  </span>
                  {model.stalled > 0 && (
                    <Sub warn>{model.stalled.toLocaleString('en-US')} stalled</Sub>
                  )}
                </td>
                <td className={`${TABLE_CELL} whitespace-nowrap`}>
                  {model.ready.toLocaleString('en-US')}
                  {model.oldest_ready_at !== null && (
                    <Sub>
                      <span title={exactText(model.oldest_ready_at)}>
                        oldest {spanText(now - model.oldest_ready_at)}
                      </span>
                      {model.ready_owners > 1 && ` · ${model.ready_owners} owners`}
                    </Sub>
                  )}
                </td>
                <td className={`${TABLE_CELL} whitespace-nowrap`}>
                  {model.backing_off.toLocaleString('en-US')}
                  {model.next_retry_at !== null && (
                    <Sub>
                      <span title={exactText(model.next_retry_at)}>
                        next {relativeText(model.next_retry_at, now)}
                      </span>
                    </Sub>
                  )}
                </td>
                <td className={`${TABLE_CELL} whitespace-nowrap`}>
                  {model.paused.toLocaleString('en-US')}
                  {model.held > 0 && (
                    <Sub>
                      <span title="In batches that take no claims now: being prepared, cancelling, being deleted or past their window.">
                        + {model.held.toLocaleString('en-US')} held
                      </span>
                    </Sub>
                  )}
                </td>
                <td
                  className={`${TABLE_CELL} whitespace-nowrap`}
                  title="Queued again after a failed attempt"
                >
                  {model.retrying.toLocaleString('en-US')}
                </td>
                <td className={`${TABLE_CELL} whitespace-nowrap`}>
                  {health.yield_to_interactive ? (
                    model.interactive.toLocaleString('en-US')
                  ) : (
                    <span title="Batch work does not yield to interactive traffic">—</span>
                  )}
                </td>
                <td className={TABLE_CELL}>
                  <span className={state.warn ? 'text-amber-700' : 'text-gray-700'}>
                    {state.text}
                  </span>
                  {state.help && <Sub>{state.help}</Sub>}
                  {streak > 0 && (
                    <Sub warn>
                      {streak} of {health.this_worker?.cooldown_failures} failures in a row here
                    </Sub>
                  )}
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

function WorkersTable({ health }: { health: BatchHealth }) {
  const now = health.generated_at;
  const own = health.this_worker;
  if (health.workers.length === 0) {
    return <p className="text-[12px] text-gray-500">No batch worker was seen lately.</p>;
  }
  return (
    <div className={`${PANEL} relative overflow-x-auto`}>
      <table className="min-w-full divide-y divide-gray-200">
        <thead>
          <tr>
            <th className={`${TABLE_HEAD_CELL} whitespace-nowrap`}>Worker</th>
            <th className={`${TABLE_HEAD_CELL} whitespace-nowrap text-right`}>Running</th>
            <th className={`${TABLE_HEAD_CELL} whitespace-nowrap`}>Next lease end</th>
            <th className={`${TABLE_HEAD_CELL} whitespace-nowrap`}>Last seen</th>
          </tr>
        </thead>
        <tbody className="divide-y divide-gray-100">
          {health.workers.map((worker) => (
            <tr key={worker.worker_id} data-testid={`health-worker-${worker.worker_id}`}>
              <td className={TABLE_CELL}>
                <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
                  <span className="break-all font-mono text-[12px]">{worker.worker_id}</span>
                  {own?.worker_id === worker.worker_id && (
                    <span className={`${PILL} whitespace-nowrap bg-blue-50 text-blue-700`}>
                      {own.draining ? 'this process · draining' : 'this process'}
                    </span>
                  )}
                </div>
              </td>
              <td className={`${TABLE_CELL} whitespace-nowrap text-right`}>
                {worker.running.toLocaleString('en-US')}
                {worker.stalled > 0 && (
                  <Sub warn>{worker.stalled.toLocaleString('en-US')} lease(s) ran out</Sub>
                )}
              </td>
              <td className={`${TABLE_CELL} whitespace-nowrap`}>
                {worker.lease_expires_at === null ? (
                  '—'
                ) : (
                  <span title={exactText(worker.lease_expires_at)}>
                    {relativeText(worker.lease_expires_at, now)}
                  </span>
                )}
              </td>
              <td className={`${TABLE_CELL} whitespace-nowrap`}>
                {worker.seen_at === null ? (
                  <span
                    className="text-amber-700"
                    title="No heartbeat lately: a worker that stopped while holding requests"
                  >
                    not lately
                  </span>
                ) : (
                  <span title={exactText(worker.seen_at)}>{agoText(worker.seen_at, now)}</span>
                )}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function PausedList({ health }: { health: BatchHealth }) {
  if (health.paused.length === 0) {
    return <p className="text-[12px] text-gray-500">No batch is paused.</p>;
  }
  return (
    <ul className="space-y-1 text-[12px] text-gray-700">
      {health.paused.map((pause) => (
        <li key={pause.reason} data-testid={`health-paused-${pause.reason}`}>
          <span className="font-medium">{pauseReasonText(pause.reason)}</span>:{' '}
          {count(pause.batches, 'batch', 'batches')} of {count(pause.users, 'owner', 'owners')}
          {pause.until !== null && (
            <span className="text-gray-500" title={exactText(pause.until)}>
              {' '}
              · checked again by {clockText(pause.until)}
            </span>
          )}
        </li>
      ))}
    </ul>
  );
}

function RecentList({ health }: { health: BatchHealth }) {
  if (health.recent.length === 0) {
    return <p className="text-[12px] text-gray-500">No attempt of an unfinished batch ended.</p>;
  }
  return (
    <ul className="flex flex-wrap gap-1.5">
      {health.recent.map((row) => {
        const outcome = outcomeText(row.outcome);
        return (
          <li
            key={`${row.outcome}:${row.code}`}
            className={`${PILL} ${outcome.tone}`}
            title={outcome.help}
          >
            {outcome.label}
            {row.code && <span className="ml-1 font-mono">{row.code}</span>}
            <span className="ml-1.5 font-semibold">{row.attempts.toLocaleString('en-US')}</span>
          </li>
        );
      })}
    </ul>
  );
}

function HealthTiles({ health }: { health: BatchHealth }) {
  const running = sum(health.models, 'running');
  const stalled = sum(health.models, 'stalled');
  const ready = sum(health.models, 'ready');
  const backingOff = sum(health.models, 'backing_off');
  const paused = sum(health.models, 'paused');
  const held = sum(health.models, 'held');
  const waiting = ready + backingOff + paused + held;
  const workers = health.workers.filter((worker) => worker.seen_at !== null || worker.running > 0);
  const attempts = health.recent.reduce((total, row) => total + row.attempts, 0);
  const byOutcome = (outcome: string) =>
    health.recent
      .filter((row) => row.outcome === outcome)
      .reduce((total, row) => total + row.attempts, 0);
  const waitingParts = [
    ready && `${ready.toLocaleString('en-US')} ready`,
    backingOff && `${backingOff.toLocaleString('en-US')} backing off`,
    paused && `${paused.toLocaleString('en-US')} paused`,
    held && `${held.toLocaleString('en-US')} held`,
  ].filter(Boolean);
  const outcomeParts = [
    `${byOutcome('succeeded').toLocaleString('en-US')} succeeded`,
    byOutcome('retry') && `${byOutcome('retry').toLocaleString('en-US')} retried`,
    byOutcome('failed') && `${byOutcome('failed').toLocaleString('en-US')} failed`,
  ].filter(Boolean);
  return (
    <dl className="grid grid-cols-2 gap-3 lg:grid-cols-4">
      <StatTile
        label="Running now"
        value={running.toLocaleString('en-US')}
        detail={
          stalled > 0 ? (
            <span className="text-amber-700">{stalled.toLocaleString('en-US')} stalled</span>
          ) : (
            `on ${count(
              health.models.filter((model) => model.running > 0).length,
              'model',
              'models',
            )}`
          )
        }
      />
      <StatTile
        label="Waiting"
        value={waiting.toLocaleString('en-US')}
        detail={waitingParts.length ? waitingParts.join(' · ') : 'Nothing queued'}
      />
      <StatTile
        label="Workers"
        value={workers.length.toLocaleString('en-US')}
        detail={
          health.this_worker
            ? `this process runs ${health.this_worker.items_running.toLocaleString('en-US')}`
            : 'none in this process'
        }
      />
      <StatTile
        label="Last hour"
        value={attempts.toLocaleString('en-US')}
        valueTitle="Attempts of unfinished batches that ended in the last hour"
        detail={attempts ? outcomeParts.join(' · ') : 'No attempts'}
      />
    </dl>
  );
}

/**
 * What batch work is doing now, across every gateway process, and why what
 * waits is waiting: for capacity, a retry backoff, a pause, a held model or a
 * worker that stopped. Asks again every 15 seconds while the page is shown.
 * Shows no prompt or answer.
 */
export function BatchHealthSection() {
  const [health, setHealth] = useState<BatchHealth | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const generation = useRef(0);

  const load = useCallback(async () => {
    const mine = ++generation.current;
    setLoading(true);
    try {
      const next = await getBatchHealth();
      if (mine !== generation.current) return;
      setHealth(next);
      setError(null);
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
    }, HEALTH_REFRESH_MS);
    return () => {
      clearInterval(timer);
      // An answer arriving after the section is gone is dropped.
      generation.current += 1;
    };
  }, [load]);

  const problems = health ? healthProblems(health) : [];
  return (
    <AdminSection
      title="Batch processing now"
      description="Across every gateway process: what runs, what waits and why, and how the last hour's attempts of unfinished batches went. Refreshes every 15 seconds; shows no prompt or answer."
      actions={
        <div className="flex items-center gap-2">
          {health && (
            <span className="text-[11px] text-gray-500" title={exactText(health.generated_at)}>
              As of {clockText(health.generated_at)}
            </span>
          )}
          <button
            type="button"
            className={BUTTON_SECONDARY}
            disabled={loading}
            aria-busy={loading || undefined}
            onClick={() => void load()}
          >
            Refresh
          </button>
        </div>
      }
    >
      {error && (
        <div className="mb-3">
          <AdminNotice tone="error">
            {health ? `Could not refresh (${error}); showing the earlier state.` : error}
          </AdminNotice>
        </div>
      )}
      {!health ? (
        error ? null : (
          <AdminLoading label="Loading batch processing" />
        )
      ) : (
        <div className="space-y-4" data-testid="batch-health">
          {problems.length > 0 && (
            <div className="space-y-2" role="status">
              {problems.map((problem) => (
                <AdminNotice key={problem.text} tone={problem.tone}>
                  {problem.text}
                </AdminNotice>
              ))}
            </div>
          )}
          <HealthTiles health={health} />
          {health.models.length === 0 ? (
            <AdminEmptyState title="No open batch requests">
              No batch request is queued or running.
            </AdminEmptyState>
          ) : (
            <ModelsTable health={health} />
          )}
          <div className="grid gap-4 lg:grid-cols-2">
            <div className="min-w-0">
              <h3 className={`${FIELD_LABEL} mb-2`}>Workers</h3>
              <WorkersTable health={health} />
            </div>
            <div className="min-w-0 space-y-4">
              <div>
                <h3 className={`${FIELD_LABEL} mb-2`}>Paused batches</h3>
                <PausedList health={health} />
              </div>
              <div>
                <h3 className={`${FIELD_LABEL} mb-2`}>Attempts in the last hour</h3>
                <RecentList health={health} />
              </div>
            </div>
          </div>
        </div>
      )}
    </AdminSection>
  );
}
