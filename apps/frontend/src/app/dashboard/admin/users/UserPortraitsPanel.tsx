'use client';

import { useEffect, useState } from 'react';

import { AdminLoading } from '@/components/features/admin/AdminPrimitives';
import { PILL } from '@/components/features/admin/adminStyles';
import { RiskPill, UserPortraitCard } from '@/components/features/admin/UserPortraitCard';
import {
  getUserPortraitDays,
  getUserPortraitHistory,
  type UserPortrait,
  type UserPortraitDaySummary,
} from '@/lib/api/admin';
import { getErrorMessage } from '@/lib/utils/errors';

import { UserPortraitMonth } from './UserPortraitMonth';

/** Full portraits shown until an administrator picks another number. */
export const DEFAULT_FULL_DAYS = 3;
/** The most full portraits the history route returns. */
export const MAX_FULL_DAYS = 90;
const STORAGE_KEY = 'admin.userPortraits.fullDays';

const NUMBER = new Intl.NumberFormat('en-US');

function clampDays(value: number): number {
  if (!Number.isFinite(value)) return DEFAULT_FULL_DAYS;
  return Math.min(MAX_FULL_DAYS, Math.max(0, Math.round(value)));
}

function storedFullDays(): number {
  if (typeof window === 'undefined') return DEFAULT_FULL_DAYS;
  try {
    const raw = window.localStorage.getItem(STORAGE_KEY);
    return raw === null ? DEFAULT_FULL_DAYS : clampDays(Number(raw));
  } catch {
    return DEFAULT_FULL_DAYS;
  }
}

function cardId(day: string): string {
  return `portrait-day-${day}`;
}

function DayStatus({ day }: { day: UserPortraitDaySummary }) {
  if (day.status === 'ok') return <RiskPill risk={day.risk} />;
  if (day.status === 'no_content') {
    return <span className={`${PILL} bg-gray-100 text-gray-500`}>no prompts</span>;
  }
  return <span className={`${PILL} bg-red-50 text-red-600`}>failed</span>;
}

/**
 * The account's portraits in its admin detail panel: the past 30 days (their
 * numbers and a model-written summary), every day in brief, then the full
 * portraits of the latest N days (N chosen by the administrator and kept in
 * this browser). Written on the days its spend crossed the line
 * (Users → Portraits). Administrators only: the account never sees them.
 */
export function UserPortraitsPanel({ userId }: { userId: string }) {
  const [days, setDays] = useState<UserPortraitDaySummary[] | null>(null);
  const [portraits, setPortraits] = useState<UserPortrait[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  // The panel renders only in the browser, after an account is picked.
  const [fullDays, setFullDays] = useState(storedFullDays);
  const [scrollTo, setScrollTo] = useState<string | null>(null);

  useEffect(() => {
    let live = true;
    setDays(null);
    getUserPortraitDays(userId)
      .then((rows) => live && setDays(rows))
      .catch((e) => live && setError(getErrorMessage(e)));
    return () => {
      live = false;
    };
  }, [userId]);

  useEffect(() => {
    if (fullDays === 0) {
      setPortraits([]);
      return;
    }
    let live = true;
    getUserPortraitHistory(userId, fullDays)
      .then((rows) => live && setPortraits(rows))
      .catch((e) => live && setError(getErrorMessage(e)));
    return () => {
      live = false;
    };
  }, [userId, fullDays]);

  // Scroll once the card of a day picked in the list has rendered.
  useEffect(() => {
    if (!scrollTo || !portraits?.some((p) => p.day === scrollTo)) return;
    document.getElementById(cardId(scrollTo))?.scrollIntoView?.({ behavior: 'smooth' });
    setScrollTo(null);
  }, [scrollTo, portraits]);

  const chooseFullDays = (value: number) => {
    const next = clampDays(value);
    setFullDays(next);
    try {
      window.localStorage.setItem(STORAGE_KEY, String(next));
    } catch {
      // Private mode: the choice lasts for this panel only.
    }
  };

  const openDay = (index: number, day: string) => {
    if (index >= fullDays) chooseFullDays(index + 1);
    setScrollTo(day);
  };

  const shown = portraits?.slice(0, fullDays) ?? [];

  return (
    <div className="space-y-3 rounded-lg border border-gray-200 bg-white p-4">
      <div className="flex items-baseline gap-2 text-[11px] font-medium uppercase tracking-wide text-gray-500">
        Daily portraits
        {days && days.length > 0 && (
          <span className="normal-case tracking-normal text-gray-400">
            {days.length} {days.length === 1 ? 'day' : 'days'}
          </span>
        )}
      </div>
      {error && <p className="text-[12px] text-red-600">{error}</p>}
      {!days && !error && <AdminLoading size="sm" />}
      {days && days.length === 0 && (
        <p className="text-[12px] text-gray-500">
          No portrait yet: one is written on each day this account&apos;s spend crosses the line set
          in Users → Portraits.
        </p>
      )}

      {days && days.length > 0 && (
        <>
          <UserPortraitMonth userId={userId} />
          <ul
            aria-label="Every day in brief"
            className="max-h-60 divide-y divide-gray-100 overflow-y-auto rounded-md border border-gray-100"
          >
            {days.map((d, index) => (
              <li key={d.day}>
                <button
                  type="button"
                  onClick={() => openDay(index, d.day)}
                  disabled={index >= MAX_FULL_DAYS}
                  title={
                    index >= MAX_FULL_DAYS
                      ? `Only the latest ${MAX_FULL_DAYS} days open in full`
                      : 'Show this day in full'
                  }
                  className="flex w-full items-center gap-2 px-2 py-1 text-left text-[12px] hover:bg-gray-50 disabled:cursor-default disabled:hover:bg-transparent"
                >
                  <span className="w-[5.5rem] shrink-0 font-mono text-gray-700">{d.day}</span>
                  <span className="w-20 shrink-0">
                    <DayStatus day={d} />
                  </span>
                  <span className="w-14 shrink-0 text-right tabular-nums text-gray-700">
                    ${d.cost_usd.toFixed(2)}
                  </span>
                  <span className="w-16 shrink-0 text-right tabular-nums text-gray-500">
                    {NUMBER.format(d.requests)} req
                  </span>
                  <span className="min-w-0 flex-1 truncate text-gray-500">
                    {d.topics.join(', ')}
                  </span>
                </button>
              </li>
            ))}
          </ul>

          <label className="flex items-center gap-2 text-[12px] text-gray-600">
            Full portraits of the latest
            <input
              type="number"
              min={0}
              max={MAX_FULL_DAYS}
              value={fullDays}
              onChange={(e) => chooseFullDays(e.target.valueAsNumber)}
              aria-label="Days shown in full"
              className="h-7 w-16 rounded-md border border-gray-200 px-2 text-[12px] tabular-nums"
            />
            {fullDays === 1 ? 'day' : 'days'}
          </label>

          {fullDays > 0 && !portraits && !error && <AdminLoading size="sm" />}
          {shown.map((p) => (
            <div key={p.day} id={cardId(p.day)}>
              <UserPortraitCard portrait={p} showUser={false} />
            </div>
          ))}
        </>
      )}
    </div>
  );
}
