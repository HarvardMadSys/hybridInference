'use client';

import { useCallback, useEffect, useRef, useState } from 'react';

import { AdminLoading, AdminNotice } from '@/components/features/admin/AdminPrimitives';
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
  exactText,
  ITEM_STATUS_TONE,
  outcomeText,
  relativeText,
  spanText,
} from '@/components/features/admin/batchHealthText';
import { usd } from '@/components/features/admin/batchUsage';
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

/** Where a request stands now: when it is tried next, who runs it, when it finished. */
function Standing({ item, now }: { item: AdminBatchItemStatus; now: number }) {
  if (item.status === 'queued') {
    if (item.next_attempt_at !== null && item.next_attempt_at > now) {
      return (
        <span title={exactText(item.next_attempt_at)}>
          Next try {relativeText(item.next_attempt_at, now)}
        </span>
      );
    }
    // What keeps a model's work waiting (its cap, a hold, a pause) is the
    // model's, not the request's: Batch processing now says it per model.
    return (
      <span title="Why a model's work waits is under Batch processing now.">
        {item.attempts > 0 ? 'Due again; waits to be claimed' : 'Waits to be claimed'}
      </span>
    );
  }
  if (item.status === 'running') {
    const ranOut = item.lease_expires_at !== null && item.lease_expires_at <= now;
    return (
      <>
        <span className="block break-all font-mono text-[11px]">{item.claimed_by ?? '—'}</span>
        {item.lease_expires_at !== null && (
          <span
            className={`block text-[11px] ${ranOut ? 'text-amber-700' : 'text-gray-500'}`}
            title={exactText(item.lease_expires_at)}
          >
            {ranOut
              ? `Lease ran out ${agoText(item.lease_expires_at, now)}: taken back at the next claim`
              : `Lease ends ${relativeText(item.lease_expires_at, now)}`}
          </span>
        )}
      </>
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

function Breakdown({
  breakdown,
  onStatus,
}: {
  breakdown: AdminBatchBreakdown;
  onStatus: (status: BatchItemStatus) => void;
}) {
  return (
    <div className="grid gap-3 md:grid-cols-2">
      <div>
        <h4 className={`${FIELD_LABEL} mb-1.5`}>Requests by status and last error</h4>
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
      <div>
        <h4 className={`${FIELD_LABEL} mb-1.5`}>Every attempt by outcome</h4>
        {breakdown.attempts.length === 0 ? (
          <p className="text-[12px] text-gray-500">No attempt yet.</p>
        ) : (
          <ul className="flex flex-wrap gap-1.5">
            {breakdown.attempts.map((row) => {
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
    </div>
  );
}

/**
 * One batch's requests as the worker sees them, for administrators: how they
 * stand by status and error, how every attempt ended (retries of requests
 * that succeeded in the end included), and each request's attempts, last
 * error, next try or lease, tokens and cost. Shows no prompt or answer, so it
 * needs no stored content and records no audited read.
 */
export function BatchDiagnosticsPanel({ batchId }: { batchId: string }) {
  const [status, setStatus] = useState<BatchItemStatus | ''>('');
  const [items, setItems] = useState<AdminBatchItemStatus[]>([]);
  const [breakdown, setBreakdown] = useState<AdminBatchBreakdown | null>(null);
  const [now, setNow] = useState(() => Math.floor(Date.now() / 1000));
  const [next, setNext] = useState<number | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const generation = useRef(0);

  const load = useCallback(
    async (after: number) => {
      const mine = ++generation.current;
      setLoading(true);
      setError(null);
      try {
        const page = await getAdminBatchItems(batchId, { status, after });
        if (mine !== generation.current) return;
        setItems((shown) => (after === 0 ? page.data : [...shown, ...page.data]));
        if (page.breakdown) setBreakdown(page.breakdown);
        if (page.generated_at) setNow(page.generated_at);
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
                <th className={TABLE_HEAD_CELL}>Request</th>
                <th className={TABLE_HEAD_CELL}>Status</th>
                <th className={TABLE_HEAD_CELL}>Attempts</th>
                <th className={`${TABLE_HEAD_CELL} min-w-[240px]`}>Last error</th>
                <th className={TABLE_HEAD_CELL}>Where it stands</th>
                <th className={TABLE_HEAD_CELL}>Tokens</th>
                <th className={TABLE_HEAD_CELL}>Cost</th>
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
                    <Standing item={item} now={now} />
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
                      <span
                        className="text-amber-700"
                        title="An attempt was sent upstream and its answer lost: what it cost is not known"
                      >
                        unknown
                        {item.cost_usd ? ` (≥ ${usd(item.cost_usd)})` : ''}
                      </span>
                    ) : item.cost_usd === null ? (
                      '—'
                    ) : (
                      usd(item.cost_usd)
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
