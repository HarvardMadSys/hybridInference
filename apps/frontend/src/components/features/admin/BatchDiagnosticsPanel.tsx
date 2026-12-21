'use client';

import { useCallback, useEffect, useRef, useState } from 'react';

import { AdminLoading, AdminNotice } from '@/components/features/admin/AdminPrimitives';
import {
  BUTTON_SECONDARY,
  GROUP_LABEL,
  PANEL,
  PILL,
  TABLE_CELL,
  COLUMN_HEAD_CELL,
} from '@/components/features/admin/adminStyles';
import { useNowSeconds } from '@/components/features/admin/batchHealthContext';
import {
  agoText,
  exactText,
  ITEM_STATUS_TONE,
  outcomeText,
  spanText,
  untilText,
} from '@/components/features/admin/batchHealthText';
import type { ModelLiveKind, ModelLiveState } from '@/components/features/admin/batchLiveState';
import { Usd, usd, usdExact } from '@/components/features/admin/batchUsage';
import { Select } from '@/components/ui/Select';
import {
  getAdminBatchItems,
  type AdminBatchBreakdown,
  type AdminBatchItemStatus,
  type BatchItemStatus,
} from '@/lib/api/batches';
import { getErrorMessage } from '@/lib/utils/errors';

const ITEM_STATUSES: (BatchItemStatus | '')[] = [
  '',
  'queued',
  'running',
  'completed',
  'failed',
  'expired',
  'cancelled',
];

function isItemStatus(value: string): value is BatchItemStatus {
  return (ITEM_STATUSES as string[]).includes(value) && value !== '';
}

/** Model states that keep each of the model's queued requests from starting. */
const MODEL_WAITS = new Set<ModelLiveKind>([
  'stopped',
  'reserved',
  'lab_off',
  'gpu_wait',
  'error_pause',
  'full',
]);

/**
 * The cost of a request one of whose attempts was sent upstream and its
 * answer lost. What its other attempts are known to cost is a lower bound:
 * shown rounded down to the cent, left out below one, exact in the title.
 */
function UnknownCost({ known }: { known: number | null }) {
  // A hair over, so that a binary fraction just under a cent is not rounded down past it.
  const cents = known ? Math.floor(known * 100 + 1e-9) / 100 : 0;
  return (
    <span
      className="text-amber-700"
      title={`${known ? `At least ${usdExact(known)}. ` : ''}An attempt was sent upstream and its answer lost: what it cost is not known`}
    >
      unknown{cents > 0 ? ` (≥ ${usd(cents)})` : ''}
    </span>
  );
}

/**
 * Where a request stands now: when it is tried next and why it waits (its
 * model's state, from the Batches pages' health read), that it runs, or when
 * it ended. Which worker runs it and its lease go in the title.
 */
function Standing({
  item,
  now,
  model,
}: {
  item: AdminBatchItemStatus;
  now: number;
  model?: ModelLiveState;
}) {
  if (item.status === 'queued') {
    const waits = model && MODEL_WAITS.has(model.kind) ? model : undefined;
    if (item.next_attempt_at !== null && item.next_attempt_at > now) {
      // A delay of its own: a retry after an error, or a wait for its model's
      // GPU (the gateway records no error for that).
      const why = waits?.kind === 'gpu_wait' ? waits.label : item.error ? 'After an error' : null;
      return (
        <span title={exactText(item.next_attempt_at)}>
          Next try {untilText(item.next_attempt_at, now)}
          {why && <span className="block text-[11px] text-gray-500">{why}</span>}
        </span>
      );
    }
    if (waits) {
      return <span title={waits.detail}>{waits.label}</span>;
    }
    return (
      <span title="It starts once its model has a free batch slot, up to its owner’s plan limit.">
        {item.attempts > 0 ? 'Waiting to retry' : 'Waiting to start'}
      </span>
    );
  }
  if (item.status === 'running') {
    const lease = item.lease_expires_at;
    const runBy = item.claimed_by ? `Run by the batch worker ${item.claimed_by}` : 'Running';
    if (lease !== null && lease <= now) {
      return (
        <span
          className="text-amber-700"
          title={`${runBy}, whose lease ran out ${exactText(lease)}.`}
        >
          Left by a stopped process {agoText(lease, now)}
          <span className="block text-[11px]">It restarts automatically</span>
        </span>
      );
    }
    return (
      <span title={lease !== null ? `${runBy}; its lease ends ${exactText(lease)}.` : runBy}>
        Running
      </span>
    );
  }
  if (item.completed_at !== null) {
    return (
      <span title={exactText(item.completed_at)}>
        Ended {agoText(item.completed_at, now)}
        {item.started_at !== null && (
          <span className="block text-[11px] text-gray-500">
            {spanText(item.completed_at - item.started_at)} after its first start
          </span>
        )}
      </span>
    );
  }
  return <span>—</span>;
}

/**
 * Attempts put back before they were sent (a model waiting for its GPU, an
 * owner at their limit, a pause): a wait, not an outcome, so the attempts by
 * outcome leave them out.
 */
const UNSENT_OUTCOME = 'released';

function Breakdown({
  breakdown,
  onStatus,
}: {
  breakdown: AdminBatchBreakdown;
  onStatus: (status: BatchItemStatus) => void;
}) {
  const attempts = breakdown.attempts.filter((row) => row.outcome !== UNSENT_OUTCOME);
  // Only attempts put back: nothing was sent, so there is no outcome to show.
  const showAttempts = attempts.length > 0 || breakdown.attempts.length === 0;
  return (
    <div className={`grid gap-3 ${showAttempts ? 'md:grid-cols-2' : ''}`}>
      <div>
        <h4 className={`${GROUP_LABEL} mb-1.5`}>Requests by status and last error</h4>
        <ul className="flex flex-wrap gap-1.5">
          {breakdown.items.map((row) => (
            <li key={`${row.status}:${row.code}`}>
              <button
                type="button"
                className={`${PILL} ${ITEM_STATUS_TONE[row.status] ?? 'bg-gray-100 text-gray-700'} hover:ring-1 hover:ring-gray-300`}
                title={`${row.attempts.toLocaleString('en-US')} attempts in all; select to list them`}
                onClick={() => isItemStatus(row.status) && onStatus(row.status)}
              >
                {row.status}
                {row.code && <span className="ml-1 font-mono">{row.code}</span>}
                <span className="ml-1.5 font-semibold">{row.items.toLocaleString('en-US')}</span>
              </button>
            </li>
          ))}
        </ul>
      </div>
      {showAttempts && (
        <div>
          <h4 className={`${GROUP_LABEL} mb-1.5`}>Every attempt by outcome</h4>
          {attempts.length === 0 ? (
            <p className="text-[12px] text-gray-500">No attempt yet.</p>
          ) : (
            <ul className="flex flex-wrap gap-1.5">
              {attempts.map((row) => {
                const outcome = outcomeText(row.outcome);
                return (
                  <li
                    key={`${row.outcome}:${row.code}`}
                    className={`${PILL} ${outcome.tone}`}
                    title={outcome.help}
                  >
                    {outcome.label}
                    {row.code && <span className="ml-1 font-mono">{row.code}</span>}
                    <span className="ml-1.5 font-semibold">
                      {row.attempts.toLocaleString('en-US')}
                    </span>
                  </li>
                );
              })}
            </ul>
          )}
        </div>
      )}
    </div>
  );
}

/**
 * One batch's requests as the worker sees them, for administrators: how they
 * stand by status and error, how every attempt sent ended (retries of
 * requests that succeeded in the end included), and each request's attempts,
 * last error, where it stands, tokens and cost. `modelStates` (by model id)
 * says why a queued request waits. Shows no prompt or answer, so it needs no
 * stored content and records no audited read.
 *
 * Read when it opens, when the status filter changes and on Reload, never on
 * a timer: the counts read every request and attempt of the batch, so their
 * cost grows with its size, and the batch's row above already updates. "As
 * of" says how old the read is, and where each request stands runs on with
 * the clock between reads.
 */
export function BatchDiagnosticsPanel({
  batchId,
  modelStates,
}: {
  batchId: string;
  modelStates?: Record<string, ModelLiveState>;
}) {
  const [status, setStatus] = useState<BatchItemStatus | ''>('');
  const [items, setItems] = useState<AdminBatchItemStatus[]>([]);
  const [breakdown, setBreakdown] = useState<AdminBatchBreakdown | null>(null);
  // The gateway's clock at its last answer, and how far it is ahead of this
  // browser's: where each request stands is told by the gateway's clock.
  const [answeredAt, setAnsweredAt] = useState(0);
  const [skew, setSkew] = useState(0);
  // When the last answer arrived, by this browser's clock.
  const [loadedAt, setLoadedAt] = useState<number | null>(null);
  const [next, setNext] = useState<number | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const generation = useRef(0);
  const clock = useNowSeconds();
  const now = Math.max(answeredAt, clock + skew);

  const load = useCallback(
    async (after: number) => {
      const mine = ++generation.current;
      setLoading(true);
      setError(null);
      try {
        const page = await getAdminBatchItems(batchId, { status, after });
        if (mine !== generation.current) return;
        const arrived = Date.now() / 1000;
        setItems((shown) => (after === 0 ? page.data : [...shown, ...page.data]));
        if (page.breakdown) setBreakdown(page.breakdown);
        if (page.generated_at) {
          setAnsweredAt(page.generated_at);
          setSkew(page.generated_at - arrived);
        }
        setLoadedAt(arrived);
        setNext(page.has_more ? page.last_id : null);
      } catch (err) {
        if (mine === generation.current) setError(getErrorMessage(err));
      } finally {
        if (mine === generation.current) setLoading(false);
      }
    },
    [batchId, status],
  );

  useEffect(() => {
    void load(0);
    return () => {
      generation.current += 1;
    };
  }, [load]);

  return (
    <div className="space-y-3" data-testid={`diagnostics-${batchId}`}>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <p className="text-[11px] text-gray-500">
          Each request&apos;s attempts, last error and where it stands. No prompt or answer is
          shown.
        </p>
        <div className="flex items-center gap-2">
          <Select<BatchItemStatus | ''>
            aria-label="Request status"
            value={status}
            onValueChange={setStatus}
            options={ITEM_STATUSES.map((value) => ({
              value,
              label: value || 'Any status',
            }))}
            className="w-36"
          />
          {loadedAt !== null && (
            <span
              className="whitespace-nowrap text-[11px] text-gray-500"
              title={exactText(loadedAt)}
            >
              As of {agoText(loadedAt, clock)}
            </span>
          )}
          <button
            type="button"
            className={BUTTON_SECONDARY}
            disabled={loading}
            aria-busy={loading || undefined}
            onClick={() => void load(0)}
          >
            Reload
          </button>
        </div>
      </div>
      {error && <AdminNotice tone="error">{error}</AdminNotice>}
      {breakdown && <Breakdown breakdown={breakdown} onStatus={setStatus} />}
      {items.length === 0 && loading ? (
        <AdminLoading label="Loading requests" />
      ) : items.length === 0 ? (
        error ? null : (
          <p className="text-[12px] text-gray-500">
            {status ? `No request is ${status}.` : 'This batch has no requests.'}
          </p>
        )
      ) : (
        <div className={`${PANEL} relative overflow-x-auto`}>
          <table className="min-w-full divide-y divide-gray-200">
            <thead>
              <tr>
                <th className={COLUMN_HEAD_CELL}>Request</th>
                <th className={COLUMN_HEAD_CELL}>Status</th>
                <th className={COLUMN_HEAD_CELL}>Attempts</th>
                <th className={`${COLUMN_HEAD_CELL} min-w-[240px]`}>Last error</th>
                <th className={COLUMN_HEAD_CELL}>Where it stands</th>
                <th className={COLUMN_HEAD_CELL}>Tokens</th>
                <th className={COLUMN_HEAD_CELL}>Cost</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-gray-100">
              {items.map((item) => (
                <tr key={item.id} data-testid={`item-${item.custom_id}`}>
                  <td className={TABLE_CELL}>
                    <span className="font-mono text-[12px] text-gray-900">{item.custom_id}</span>
                    <span className="block text-[11px] text-gray-500">{item.model_id}</span>
                    {item.request_id && (
                      <span
                        className="block font-mono text-[11px] text-gray-500"
                        title="The request id of its last attempt, as in the request log"
                      >
                        {item.request_id}
                      </span>
                    )}
                  </td>
                  <td className={`${TABLE_CELL} whitespace-nowrap`}>
                    <span
                      className={`${PILL} ${ITEM_STATUS_TONE[item.status] ?? 'bg-gray-100 text-gray-700'}`}
                    >
                      {item.status}
                      {item.status_code ? ` · ${item.status_code}` : ''}
                    </span>
                  </td>
                  <td className={`${TABLE_CELL} whitespace-nowrap`}>
                    {item.attempts.toLocaleString('en-US')}
                  </td>
                  <td className={TABLE_CELL}>
                    {item.error ? (
                      <span className="text-[12px] text-red-700">
                        {item.error.code && (
                          <span className="font-mono">
                            {item.error.code}
                            {item.error.status ? ` (${item.error.status})` : ''}
                          </span>
                        )}
                        {item.error.message && (
                          <span
                            className="block break-words text-gray-700"
                            title={item.error.message}
                          >
                            {item.error.message}
                          </span>
                        )}
                      </span>
                    ) : (
                      <span className="text-gray-500">—</span>
                    )}
                  </td>
                  <td className={`${TABLE_CELL} text-[12px]`}>
                    <Standing item={item} now={now} model={modelStates?.[item.model_id]} />
                  </td>
                  <td className={`${TABLE_CELL} whitespace-nowrap text-[12px]`}>
                    {item.prompt_tokens === null ? (
                      '—'
                    ) : (
                      <>
                        {item.prompt_tokens.toLocaleString('en-US')} in ·{' '}
                        {(item.completion_tokens ?? 0).toLocaleString('en-US')} out
                      </>
                    )}
                  </td>
                  <td className={`${TABLE_CELL} whitespace-nowrap text-[12px]`}>
                    {item.cost_status === 'unknown' ? (
                      <UnknownCost known={item.cost_usd} />
                    ) : item.cost_usd === null ? (
                      '—'
                    ) : (
                      <Usd value={item.cost_usd} />
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {next !== null && (
        <button
          type="button"
          className={BUTTON_SECONDARY}
          disabled={loading}
          aria-busy={loading || undefined}
          onClick={() => void load(next)}
        >
          Show more requests
        </button>
      )}
    </div>
  );
}
