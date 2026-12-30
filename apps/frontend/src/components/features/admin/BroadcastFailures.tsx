'use client';

import { useId, useState } from 'react';

import { type BroadcastDetailResponse } from '@/lib/api/admin';
import { BUTTON_SECONDARY, CHECKBOX, CONTROL, FIELD_HINT } from './adminStyles';

/** Shown for a send time in the past, which the gateway would send at once. */
export const SCHEDULE_PASSED = 'This time has passed. Choose a later one.';

/** The statuses a broadcast ends in: only then can its failures be retried. */
const ENDED: ReadonlySet<string> = new Set(['sent', 'failed', 'cancelled']);

/**
 * Why some of a broadcast's deliveries failed, by reason, and the retry of the
 * ones that can still arrive, now or at a chosen time. Nothing when none failed.
 *
 * `onRetry` receives the ISO time to retry at, or null for now, and asks for
 * the confirmation.
 */
export function BroadcastFailures({
  detail,
  busy,
  onRetry,
}: {
  detail: BroadcastDetailResponse;
  busy: boolean;
  onRetry: (scheduledAt: string | null) => void;
}) {
  const baseId = useId();
  const [later, setLater] = useState(false);
  const [time, setTime] = useState('');
  const failed = detail.broadcast.failed_count;
  // Also when an older gateway reports no counts.
  if (!(failed > 0)) return null;

  const retryable = detail.retryable_count;
  const leftOut = failed - retryable;
  // "At a chosen time" without a valid one would be retried immediately.
  const at = later ? new Date(time) : null;
  const timeMissing = at !== null && Number.isNaN(at.getTime());
  const timePassed = at !== null && at.getTime() <= Date.now();

  return (
    <div className="mb-3 rounded-md border border-gray-200 bg-white px-3 py-2 text-[12px] text-gray-700">
      <h4 className="font-medium text-gray-900">Why deliveries failed</h4>
      <ul className="mt-1 space-y-0.5">
        {detail.failure_reasons.map((reason) => (
          <li key={reason.error} className="[overflow-wrap:anywhere]">
            <span className="tabular-nums text-red-600">
              {reason.count.toLocaleString('en-US')} ×
            </span>{' '}
            {reason.error}
          </li>
        ))}
      </ul>
      {ENDED.has(detail.broadcast.status) ? (
        <>
          {retryable > 0 ? (
            <div className="mt-2 flex flex-wrap items-center gap-x-4 gap-y-2">
              <fieldset className="flex flex-wrap items-center gap-x-4 gap-y-2">
                <legend className="sr-only">When to retry</legend>
                <label className="flex items-center gap-2">
                  <input
                    type="radio"
                    name={`${baseId}-when`}
                    className={CHECKBOX}
                    checked={!later}
                    onChange={() => setLater(false)}
                  />
                  Now
                </label>
                <label className="flex items-center gap-2">
                  <input
                    type="radio"
                    name={`${baseId}-when`}
                    className={CHECKBOX}
                    checked={later}
                    onChange={() => setLater(true)}
                  />
                  At a chosen time
                </label>
                {later ? (
                  <input
                    type="datetime-local"
                    aria-label="Retry time"
                    aria-describedby={timeMissing || timePassed ? `${baseId}-hint` : undefined}
                    className={CONTROL}
                    value={time}
                    onChange={(event) => setTime(event.target.value)}
                  />
                ) : null}
              </fieldset>
              <button
                type="button"
                className={BUTTON_SECONDARY}
                disabled={busy || timeMissing || timePassed}
                onClick={() => onRetry(at === null ? null : at.toISOString())}
              >
                Retry failed ({retryable.toLocaleString('en-US')})
              </button>
              {timeMissing || timePassed ? (
                <p id={`${baseId}-hint`} className={FIELD_HINT}>
                  {timeMissing ? 'Choose a date and time to schedule the retry.' : SCHEDULE_PASSED}
                </p>
              ) : null}
            </div>
          ) : null}
          {leftOut > 0 ? (
            <p className="mt-2 text-gray-500">
              {retryable > 0
                ? `A retry leaves out ${leftOut.toLocaleString('en-US')} of them: `
                : 'None of them can be retried: '}
              the provider reported the address as undeliverable, or the account has since been
              deleted or suspended.
            </p>
          ) : null}
        </>
      ) : null}
    </div>
  );
}
