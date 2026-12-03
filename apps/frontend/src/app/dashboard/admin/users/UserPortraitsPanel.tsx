'use client';

import { useEffect, useState } from 'react';

import { AdminLoading } from '@/components/features/admin/AdminPrimitives';
import { UserPortraitCard } from '@/components/features/admin/UserPortraitCard';
import { getUserPortraitHistory, type UserPortrait } from '@/lib/api/admin';
import { getErrorMessage } from '@/lib/utils/errors';

/** Days shown before "Show older days". */
const FIRST_DAYS = 3;

/**
 * The account's portraits in its admin detail panel: the latest first, older
 * days on request. Written on the days its spend crossed the line (Users →
 * Portraits). Administrators only: the account never sees them.
 */
export function UserPortraitsPanel({ userId }: { userId: string }) {
  const [portraits, setPortraits] = useState<UserPortrait[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [showAll, setShowAll] = useState(false);

  useEffect(() => {
    let live = true;
    getUserPortraitHistory(userId)
      .then((rows) => live && setPortraits(rows))
      .catch((e) => live && setError(getErrorMessage(e)));
    return () => {
      live = false;
    };
  }, [userId]);

  const shown = portraits ? (showAll ? portraits : portraits.slice(0, FIRST_DAYS)) : [];

  return (
    <div className="space-y-3 rounded-lg border border-gray-200 bg-white p-4">
      <div className="text-[11px] font-medium uppercase tracking-wide text-gray-500">
        Daily portraits
      </div>
      {error && <p className="text-[12px] text-red-600">{error}</p>}
      {!portraits && !error && <AdminLoading size="sm" />}
      {portraits && portraits.length === 0 && (
        <p className="text-[12px] text-gray-500">
          No portrait yet: one is written on each day this account&apos;s spend crosses the line set
          in Users → Portraits.
        </p>
      )}
      {shown.map((p) => (
        <UserPortraitCard key={p.day} portrait={p} showUser={false} />
      ))}
      {portraits && portraits.length > FIRST_DAYS && (
        <button
          type="button"
          className="text-[12px] font-medium text-gray-600 hover:text-gray-900"
          onClick={() => setShowAll((v) => !v)}
        >
          {showAll ? 'Show fewer days' : `Show ${portraits.length - FIRST_DAYS} older days`}
        </button>
      )}
    </div>
  );
}
