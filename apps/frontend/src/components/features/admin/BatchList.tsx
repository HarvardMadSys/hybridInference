'use client';

import Link from 'next/link';
import { Fragment } from 'react';

import {
  PANEL,
  PILL,
  ROW_ACTION,
  ROW_ACTION_DANGER,
  TABLE_CELL,
  COLUMN_HEAD_CELL,
} from '@/components/features/admin/adminStyles';
import { BatchDetails } from '@/components/features/admin/BatchDetails';
import { agoText, exactText } from '@/components/features/admin/batchHealthText';
import {
  batchProgress,
  finishText,
  ownerLabel,
  progressParts,
  progressText,
} from '@/components/features/admin/batchListText';
import {
  LIVE_TONE_PILL,
  type BatchLiveState,
  type LiveLink,
} from '@/components/features/admin/batchLiveState';
import { BATCH_MODELS_PATH } from '@/components/features/admin/batchRoutes';
import { KnownCost } from '@/components/features/admin/batchUsage';
import { isCancellable, type BatchHealth, type ConsoleBatch } from '@/lib/api/batches';

/** A listed batch with where it stands now. */
export interface BatchRow {
  batch: ConsoleBatch;
  state: BatchLiveState;
}

/** The id of a batch's row, so a link to the batch can scroll to it. */
export function batchRowId(batchId: string): string {
  return `batch-row-${batchId}`;
}

const COLUMNS = 7;

/** The pill, one line of detail, and where to act on it. */
function StateCell({ state }: { state: BatchLiveState }) {
  // A GPU wait has nothing to change here: its GPU job is on Models.
  const link: LiveLink | undefined =
    state.link ??
    (state.modelState?.kind === 'gpu_wait'
      ? { href: BATCH_MODELS_PATH, label: 'Models' }
      : undefined);
  return (
    <>
      <span
        className={`${PILL} whitespace-nowrap ${LIVE_TONE_PILL[state.tone]}`}
        title={state.help}
      >
        {state.label}
      </span>
      {state.detail && (
        <span className="mt-1 block text-[11px] leading-snug text-gray-600">{state.detail}</span>
      )}
      {link && (
        <Link
          href={link.href}
          prefetch={false}
          className="mt-0.5 inline-block text-[11px] font-medium text-blue-700 underline-offset-2 hover:underline"
        >
          {link.label} →
        </Link>
      )}
    </>
  );
}

/**
 * Requests by where they stand, as a thin bar, then how many are done (open)
 * or succeeded (finished), failures, and while requests run, when it should
 * finish.
 */
function ProgressCell({ batch, state, now }: BatchRow & { now: number }) {
  const progress = batchProgress(batch);
  const parts = progressParts(progress);
  const finish = state.kind === 'running' ? finishText(batch, now) : null;
  return (
    <>
      {progress.total > 0 && (
        <div
          role="img"
          aria-label={parts.map((part) => part.text).join(', ')}
          className="flex h-1.5 w-full min-w-[120px] gap-0.5 overflow-hidden rounded-full bg-gray-100"
        >
          {parts.map((part) => (
            <span
              key={part.key}
              className={`h-full min-w-[3px] ${part.swatch}`}
              style={{ flexGrow: part.count, flexBasis: 0 }}
              title={part.text}
            />
          ))}
        </div>
      )}
      <span className="mt-1 block whitespace-nowrap text-[12px] text-gray-700">
        {progressText(progress, state.finished)}
      </span>
      {/* A completed batch's state already counts its failures. */}
      {progress.failed > 0 && state.kind !== 'completed_with_failures' && (
        <span className="block text-[11px] text-red-700">
          {progress.failed.toLocaleString('en-US')} failed
        </span>
      )}
      {finish && (
        <span
          className={`block text-[11px] ${finish.late ? 'text-amber-700' : 'text-gray-500'}`}
          title={finish.title}
        >
          {finish.text}
        </span>
      )}
    </>
  );
}

/**
 * A table of batches with where each stands now, for the open and the
 * finished list alike. One batch at a time opens its details under its row.
 */
export function BatchList({
  label,
  rows,
  now,
  health,
  openId,
  onToggle,
  owner,
  onOwner,
  onCancel,
  cancelBusy = false,
}: {
  /** The table's accessible name. */
  label: string;
  rows: readonly BatchRow[];
  /** Epoch seconds. */
  now: number;
  health: BatchHealth | null;
  /** The batch whose details are open. */
  openId: string | null;
  onToggle: (batchId: string) => void;
  /** The owner the lists are narrowed to; empty for every owner. */
  owner: string;
  onOwner: (userId: string) => void;
  onCancel: (batch: ConsoleBatch) => void;
  cancelBusy?: boolean;
}) {
  return (
    // A size container, so a row's details can be as wide as the visible table.
    <div className={`${PANEL} relative overflow-x-auto`} style={{ containerType: 'inline-size' }}>
      <table className="min-w-full divide-y divide-gray-200" aria-label={label}>
        <thead>
          <tr>
            <th className={COLUMN_HEAD_CELL}>Batch</th>
            <th className={COLUMN_HEAD_CELL}>Owner</th>
            <th className={`${COLUMN_HEAD_CELL} min-w-[220px]`}>State</th>
            <th className={`${COLUMN_HEAD_CELL} min-w-[180px]`}>Progress</th>
            <th className={COLUMN_HEAD_CELL}>Cost</th>
            <th className={COLUMN_HEAD_CELL}>Created</th>
            <th className={COLUMN_HEAD_CELL}>
              <span className="sr-only">Actions</span>
            </th>
          </tr>
        </thead>
        <tbody className="divide-y divide-gray-100">
          {rows.map(({ batch, state }) => {
            const isOpen = openId === batch.id;
            const ownerId = batch.user_id ?? '';
            const name = ownerLabel(ownerId, batch.user_name, batch.user_email);
            const selected = owner !== '' && owner === ownerId;
            const detailsId = `batch-details-${batch.id}`;
            return (
              <Fragment key={batch.id}>
                <tr
                  id={batchRowId(batch.id)}
                  data-testid={`batch-${batch.id}`}
                  className={isOpen ? 'bg-gray-50' : undefined}
                >
                  <td className={`${TABLE_CELL} max-w-[18rem]`}>
                    {batch.name ? (
                      <>
                        <span className="block truncate text-gray-900" title={batch.name}>
                          {batch.name}
                        </span>
                        <span className="block font-mono text-[11px] text-gray-500">
                          {batch.id}
                        </span>
                      </>
                    ) : (
                      <span className="block font-mono text-[12px] text-gray-900">{batch.id}</span>
                    )}
                    {batch.models.length > 0 && (
                      <span className="block truncate text-[11px] text-gray-500">
                        {batch.models.join(', ')}
                      </span>
                    )}
                  </td>
                  <td className={TABLE_CELL}>
                    {ownerId ? (
                      <button
                        type="button"
                        className={`text-left text-blue-700 underline-offset-2 hover:underline ${
                          name === ownerId ? 'font-mono text-[12px]' : ''
                        }`}
                        title={`${[batch.user_email, ownerId].filter(Boolean).join(' · ')}. ${
                          selected ? 'List every owner’s batches' : 'List only this owner’s batches'
                        }.`}
                        aria-pressed={selected}
                        onClick={() => onOwner(ownerId)}
                      >
                        {name}
                      </button>
                    ) : (
                      '—'
                    )}
                  </td>
                  <td className={TABLE_CELL}>
                    <StateCell state={state} />
                  </td>
                  <td className={TABLE_CELL}>
                    <ProgressCell batch={batch} state={state} now={now} />
                  </td>
                  <td className={`${TABLE_CELL} whitespace-nowrap`}>
                    <KnownCost value={batch.cost_usd} unknown={batch.cost_unknown_attempts} />
                  </td>
                  <td
                    className={`${TABLE_CELL} whitespace-nowrap`}
                    title={batch.created_at ? exactText(batch.created_at) : undefined}
                  >
                    {batch.created_at ? agoText(batch.created_at, now) : '—'}
                  </td>
                  <td className={`${TABLE_CELL} whitespace-nowrap text-right`}>
                    <button
                      type="button"
                      className={ROW_ACTION}
                      aria-expanded={isOpen}
                      aria-controls={detailsId}
                      onClick={() => onToggle(batch.id)}
                    >
                      {isOpen ? 'Hide details' : 'Details'}
                    </button>
                    {isCancellable(batch) && (
                      <button
                        type="button"
                        className={ROW_ACTION_DANGER}
                        disabled={cancelBusy}
                        onClick={() => onCancel(batch)}
                      >
                        Cancel
                      </button>
                    )}
                  </td>
                </tr>
                {isOpen && (
                  <tr id={detailsId}>
                    <td colSpan={COLUMNS} className="bg-gray-50 px-4 py-3">
                      {/* The row spans the whole table, which scrolls when it is wider
                          than the page: the details keep to the visible width, pinned
                          left, so their controls and columns are in view. */}
                      <div className="sticky left-4" style={{ width: 'calc(100cqw - 2rem)' }}>
                        <BatchDetails batchId={batch.id} batch={batch} health={health} now={now} />
                      </div>
                    </td>
                  </tr>
                )}
              </Fragment>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}
