'use client';

import { PANEL, TABLE_CELL, COLUMN_HEAD_CELL } from '@/components/features/admin/adminStyles';
import { agoText, exactText } from '@/components/features/admin/batchHealthText';
import {
  ownerBatchesText,
  ownerLabel,
  ownerRequestsText,
} from '@/components/features/admin/batchListText';
import { KnownCost } from '@/components/features/admin/batchUsage';
import type { AdminBatchSummary } from '@/lib/api/batches';

/** An owner's requests, and how many of them failed when any did. */
function RequestsCell({ requests }: { requests: ReturnType<typeof ownerRequestsText> }) {
  return (
    <td className={`${TABLE_CELL} whitespace-nowrap`} title={requests.title}>
      {requests.text}
      {requests.failed && <span className="block text-[11px] text-red-700">{requests.failed}</span>}
    </td>
  );
}

/**
 * Who has used how much batch work: each owner's batches, requests, known
 * cost and latest batch, and the total across owners. Selecting an owner
 * narrows the page's lists to their batches.
 */
export function OwnerUsageTable({
  summary,
  owner,
  onOwner,
  now,
}: {
  summary: AdminBatchSummary;
  /** The owner the lists are narrowed to; empty for every owner. */
  owner: string;
  onOwner: (userId: string) => void;
  /** Epoch seconds. */
  now: number;
}) {
  const totals = summary.users.length > 1 ? summary.totals : null;
  const totalRequests = totals && ownerRequestsText(totals);
  return (
    <div className={`${PANEL} relative overflow-x-auto`}>
      <table className="min-w-full divide-y divide-gray-200" aria-label="Usage by owner">
        <thead>
          <tr>
            <th className={COLUMN_HEAD_CELL}>Owner</th>
            <th className={COLUMN_HEAD_CELL}>Batches</th>
            <th className={COLUMN_HEAD_CELL}>Requests</th>
            <th className={COLUMN_HEAD_CELL}>Cost</th>
            <th className={COLUMN_HEAD_CELL}>Last batch</th>
          </tr>
        </thead>
        <tbody className="divide-y divide-gray-100">
          {summary.users.map((user) => {
            const selected = owner === user.user_id;
            const label = ownerLabel(user.user_id, user.user_name, user.email);
            const requests = ownerRequestsText(user);
            return (
              <tr
                key={user.user_id}
                className={selected ? 'bg-blue-50/60' : undefined}
                data-testid={`usage-${user.user_id}`}
              >
                <td className={TABLE_CELL}>
                  <button
                    type="button"
                    className={`text-left text-blue-700 underline-offset-2 hover:underline ${
                      label === user.user_id ? 'font-mono text-[12px]' : 'font-medium'
                    }`}
                    title={`${[user.email, user.user_id].filter(Boolean).join(' · ')}. ${
                      selected ? 'List every owner’s batches' : 'List only this owner’s batches'
                    }.`}
                    aria-pressed={selected}
                    onClick={() => onOwner(user.user_id)}
                  >
                    {label}
                  </button>
                </td>
                <td className={`${TABLE_CELL} whitespace-nowrap`}>{ownerBatchesText(user)}</td>
                <RequestsCell requests={requests} />
                <td className={`${TABLE_CELL} whitespace-nowrap`}>
                  <KnownCost value={user.cost_usd} unknown={user.unknown_cost_attempts} />
                </td>
                <td
                  className={`${TABLE_CELL} whitespace-nowrap`}
                  title={user.last_created_at ? exactText(user.last_created_at) : undefined}
                >
                  {user.last_created_at ? agoText(user.last_created_at, now) : '—'}
                </td>
              </tr>
            );
          })}
        </tbody>
        {totals && totalRequests && (
          <tfoot className="border-t border-gray-200">
            <tr data-testid="usage-total">
              <td className={`${TABLE_CELL} font-medium text-gray-900`}>All owners</td>
              <td className={`${TABLE_CELL} whitespace-nowrap`}>{ownerBatchesText(totals)}</td>
              <RequestsCell requests={totalRequests} />
              <td className={`${TABLE_CELL} whitespace-nowrap`}>
                <KnownCost value={totals.cost_usd} unknown={totals.unknown_cost_attempts} />
              </td>
              <td className={TABLE_CELL} />
            </tr>
          </tfoot>
        )}
      </table>
    </div>
  );
}
