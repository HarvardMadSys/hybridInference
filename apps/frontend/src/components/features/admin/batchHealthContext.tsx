'use client';

import Link from 'next/link';
import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from 'react';

import { AdminNotice } from '@/components/features/admin/AdminPrimitives';
import { NOTICE_ACTION } from '@/components/features/admin/adminStyles';
import { agoText } from '@/components/features/admin/batchHealthText';
import { batchProblems } from '@/components/features/admin/batchLiveState';
import { getBatchHealth, type BatchHealth } from '@/lib/api/batches';
import { getErrorMessage } from '@/lib/utils/errors';

/** How often the Batches pages read `/admin/batch/health` again while shown. */
export const BATCH_HEALTH_REFRESH_MS = 15_000;

/**
 * How often a Batches page reads the on-demand GPU host's jobs
 * (`/admin/batch/model-queue`) again while shown; the host reads its
 * scheduler about once a minute.
 */
export const MODEL_QUEUE_REFRESH_MS = 60_000;

export interface BatchHealthState {
  /** The last answer; kept when a later read fails. */
  health: BatchHealth | null;
  /** Why the last read failed; null once one succeeds. */
  error: string | null;
  /** A read is under way. */
  loading: boolean;
  /** When the last answer arrived, epoch seconds by this browser's clock. */
  refreshedAt: number | null;
  /** Reads again now. */
  refresh: () => Promise<void>;
}

/**
 * The section's one health state. Exported so a test can render a page with
 * a fixed state; pages read it through `useBatchHealth`.
 */
export const BatchHealthContext = createContext<BatchHealthState | null>(null);

/**
 * Reads what batch work is doing now for every Batches page, once for the
 * section: the layout renders it, and a layout stays mounted from one of its
 * pages to the next. Reads again every 15 seconds while the page is visible
 * and no read is out, and at once on coming back to it after longer.
 */
export function BatchHealthProvider({ children }: { children: ReactNode }) {
  const [health, setHealth] = useState<BatchHealth | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [refreshedAt, setRefreshedAt] = useState<number | null>(null);
  // Only the latest read may land: an earlier one answering late is dropped.
  const generation = useRef(0);
  const askedAt = useRef(0);
  // Whether the latest read is still out. The timer waits for it rather than
  // replacing it: were every read slower than the timer, none would land.
  const reading = useRef(false);

  const refresh = useCallback(async () => {
    const mine = ++generation.current;
    askedAt.current = Date.now();
    reading.current = true;
    setLoading(true);
    try {
      const next = await getBatchHealth();
      if (mine !== generation.current) return;
      setHealth(next);
      setError(null);
      setRefreshedAt(Date.now() / 1000);
    } catch (err) {
      if (mine === generation.current) setError(getErrorMessage(err));
    } finally {
      if (mine === generation.current) {
        reading.current = false;
        setLoading(false);
      }
    }
  }, []);

  useEffect(() => {
    void refresh();
    const timer = setInterval(() => {
      if (document.visibilityState !== 'hidden' && !reading.current) void refresh();
    }, BATCH_HEALTH_REFRESH_MS);
    const onVisible = () => {
      if (
        document.visibilityState !== 'hidden' &&
        !reading.current &&
        Date.now() - askedAt.current >= BATCH_HEALTH_REFRESH_MS
      ) {
        void refresh();
      }
    };
    document.addEventListener('visibilitychange', onVisible);
    return () => {
      clearInterval(timer);
      document.removeEventListener('visibilitychange', onVisible);
      // An answer arriving after the section is gone is dropped.
      generation.current += 1;
    };
  }, [refresh]);

  const value = useMemo(
    () => ({ health, error, loading, refreshedAt, refresh }),
    [health, error, loading, refreshedAt, refresh],
  );
  return <BatchHealthContext.Provider value={value}>{children}</BatchHealthContext.Provider>;
}

/** The Batches section's health state; only inside `BatchHealthProvider`. */
export function useBatchHealth(): BatchHealthState {
  const value = useContext(BatchHealthContext);
  if (!value) {
    throw new Error('useBatchHealth needs a BatchHealthProvider (the Batches layout renders one)');
  }
  return value;
}

/** This browser's clock in epoch seconds, read again every `intervalMs`, for "10 s ago". */
export function useNowSeconds(intervalMs = 5_000): number {
  const [now, setNow] = useState(() => Date.now() / 1000);
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now() / 1000), intervalMs);
    return () => clearInterval(timer);
  }, [intervalMs]);
  return now;
}

/**
 * The faults that keep batch work from running anywhere in the deployment,
 * one line each, above the section control of every Batches page; and, once
 * for the section, a failed read of the health state. Renders nothing when
 * all is well.
 */
export function BatchProblemsBanner() {
  const { health, error, loading, refreshedAt, refresh } = useBatchHealth();
  const now = useNowSeconds();
  const problems = health ? batchProblems(health) : [];
  if (!error && problems.length === 0) return null;
  return (
    <div className="mb-4 space-y-2" data-testid="batch-problems">
      {error && (
        <AdminNotice
          tone="error"
          role="alert"
          action={
            <button
              type="button"
              className={NOTICE_ACTION}
              disabled={loading}
              onClick={() => void refresh()}
            >
              Retry
            </button>
          }
        >
          {health && refreshedAt !== null
            ? `Could not read the state of batch processing (${error}); the pages show it as of ${agoText(refreshedAt, now)}.`
            : `Could not read the state of batch processing: ${error}`}
        </AdminNotice>
      )}
      {problems.length > 0 && (
        <div className="space-y-2" role="status">
          {problems.map((problem) =>
            problem.tone === 'note' ? (
              <p
                key={problem.kind}
                className="rounded-lg border border-gray-200 bg-gray-50 px-3 py-2 text-[12px] text-gray-600"
              >
                {problem.text}
              </p>
            ) : (
              <AdminNotice
                key={problem.kind}
                tone={problem.tone}
                action={
                  problem.link && (
                    <Link href={problem.link.href} prefetch={false} className={NOTICE_ACTION}>
                      {problem.link.label}
                    </Link>
                  )
                }
              >
                {problem.text}
              </AdminNotice>
            ),
          )}
        </div>
      )}
    </div>
  );
}
