import type { AdminBatchSummary, ConsoleBatch } from '@/lib/api/batches';

/** Requests by outcome; the parts add up to the total. */
interface OutcomeCounts {
  succeeded: number;
  failed: number;
  expired: number;
  cancelled: number;
  unfinished: number;
  total: number;
}

/**
 * A summary row's requests by outcome, as each batch counts them: the
 * gateway's `failed` includes the expired requests, so they are taken out of it
 * here and shown on their own.
 */
export function summaryOutcomeCounts(usage: AdminBatchSummary['totals']): OutcomeCounts {
  const expired = usage.expired;
  return {
    succeeded: usage.completed,
    failed: Math.max(usage.failed - expired, 0),
    expired,
    cancelled: usage.cancelled,
    unfinished: Math.max(usage.requests - usage.completed - usage.failed - usage.cancelled, 0),
    total: usage.requests,
  };
}

/**
 * A dollar amount to the cent ("$0.71", "$1,234.57"); a positive amount under
 * a cent reads "<$0.01", so it is not mistaken for nothing (`usdExact` gives it
 * for a title).
 */
export function usd(value: number): string {
  if (value > 0 && value < 0.01) return '<$0.01';
  return value.toLocaleString('en-US', { style: 'currency', currency: 'USD' });
}

/** A dollar amount to the millionth, for a title: "$0.004200". */
export function usdExact(value: number): string {
  return `$${value.toFixed(6)}`;
}

/** A dollar amount to the cent, exact on hover. */
export function Usd({ value }: { value: number }) {
  return <span title={usdExact(value)}>{usd(value)}</span>;
}

const COMPACT = new Intl.NumberFormat('en-US', { notation: 'compact', maximumFractionDigits: 1 });

/** A count, exact below 10,000 and shortened above it (12.9K, 4.2M). */
export function compactNumber(value: number): string {
  return Math.abs(value) < 10_000 ? value.toLocaleString('en-US') : COMPACT.format(value);
}

/**
 * `part` as a share of `whole`, to one decimal. Never rounds to 100% while
 * anything is left out, nor to 0% while there is some.
 */
export function sharePercent(part: number, whole: number): string {
  if (whole <= 0) return '—';
  let share = Math.round((part / whole) * 1000) / 10;
  if (part < whole) share = Math.min(share, 99.9);
  if (part > 0) share = Math.max(share, 0.1);
  return `${share.toLocaleString('en-US', { maximumFractionDigits: 1 })}%`;
}

/** A known cost, exact on hover, and how many attempts it leaves out because their cost is unknown. */
export function KnownCost({ value, unknown }: { value: number; unknown: number }) {
  return (
    <>
      <Usd value={value} />
      {unknown > 0 && (
        <span
          className="block text-[11px] text-amber-700"
          title="Attempts whose request was sent but whose result was lost: their cost is unknown and not included."
        >
          + {unknown.toLocaleString('en-US')} unpriced {unknown === 1 ? 'attempt' : 'attempts'}
        </span>
      )}
    </>
  );
}

/** When a running batch should finish at its pace so far, and whether its window closes first. */
interface FinishEstimate {
  /** Epoch seconds. */
  at: number;
  /** Seconds from `now`. */
  in: number;
  /** The window closes before `at`: requests not started by then expire. */
  afterWindow: boolean;
}

/**
 * Extrapolate a running batch's finish from the requests done since it
 * started. None while it is not running, is paused, has done nothing yet
 * (there is no pace to go by) or has nothing left.
 */
export function estimatedFinish(
  batch: Pick<
    ConsoleBatch,
    'status' | 'request_counts' | 'cancelled' | 'started_at' | 'expires_at' | 'paused_until'
  >,
  now: number,
): FinishEstimate | null {
  if (batch.status !== 'in_progress' || !batch.started_at) return null;
  if (batch.paused_until && batch.paused_until > now) return null;
  const { total, completed, failed } = batch.request_counts;
  const done = completed + failed + (batch.cancelled ?? 0);
  const remaining = total - done;
  const elapsed = now - batch.started_at;
  if (done <= 0 || remaining <= 0 || elapsed <= 0) return null;
  const left = (elapsed * remaining) / done;
  const at = Math.round(now + left);
  return {
    at,
    in: Math.round(left),
    afterWindow: Boolean(batch.expires_at && at > batch.expires_at),
  };
}

/** A duration in words, to the minute: "45 min", "2 h 5 min", "3 d 4 h". */
export function durationText(seconds: number): string {
  const minutes = Math.max(1, Math.round(seconds / 60));
  if (minutes < 60) return `${minutes} min`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) {
    const rest = minutes % 60;
    return rest ? `${hours} h ${rest} min` : `${hours} h`;
  }
  const days = Math.floor(hours / 24);
  const restHours = hours % 24;
  return restHours ? `${days} d ${restHours} h` : `${days} d`;
}
