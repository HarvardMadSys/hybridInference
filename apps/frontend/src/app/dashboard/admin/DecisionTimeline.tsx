'use client';

import { useState, type ReactNode } from 'react';
import type { DecisionsRange } from '@/lib/api/admin';

// Full window span (seconds) per range, used to zero-fill bucket gaps so the
// x-axis always covers the whole window even when the backend returns only the
// non-empty buckets.
export const RANGE_WINDOW_SECONDS: Record<DecisionsRange, number> = {
  '24h': 24 * 3600,
  '7d': 7 * 24 * 3600,
  '30d': 30 * 24 * 3600,
};

export const AXIS_TICK = { fontSize: 11, fill: '#6b7280' } as const;
export const LEGEND_STYLE = { fontSize: 11, color: '#6b7280' } as const;
export const GRID_STROKE = '#e5e7eb';

export const TOOLTIP_STYLE = {
  fontSize: 12,
  borderRadius: 8,
  border: '1px solid #e5e7eb',
  boxShadow: '0 1px 3px rgba(0,0,0,0.08)',
  background: '#fff',
  padding: '6px 8px',
} as const;

// Client-side zero-fill: the backend returns only non-empty buckets, so a
// window with one burst of traffic would otherwise render a single bar
// spanning the whole chart. Generates the complete epoch-aligned series
// (matching the backend's to_timestamp(floor(epoch/bucket)*bucket) alignment)
// from the window start through now, merging server buckets in and filling
// gaps with zero buckets.
export function fillDecisionBuckets<T extends { bucket_start: string }>(
  buckets: T[],
  bucketSeconds: number,
  windowSeconds: number,
  nowMs: number,
  emptyBucket: (start: string) => T,
): T[] {
  if (!Number.isFinite(bucketSeconds) || bucketSeconds <= 0) return buckets;
  const byStart = new Map<number, T>();
  for (const bucket of buckets) {
    const epochMs = Date.parse(bucket.bucket_start);
    if (Number.isNaN(epochMs)) continue;
    byStart.set(Math.floor(epochMs / 1000 / bucketSeconds) * bucketSeconds, bucket);
  }
  const nowSec = Math.floor(nowMs / 1000);
  const startSec = Math.floor((nowSec - windowSeconds) / bucketSeconds) * bucketSeconds;
  const filled: T[] = [];
  for (let t = startSec; t <= nowSec; t += bucketSeconds) {
    filled.push(byStart.get(t) ?? emptyBucket(new Date(t * 1000).toISOString()));
  }
  return filled;
}

// With a zero-filled axis of ~24-30 categories, showing every tick label turns
// the axis to mush; aim for roughly six labels.
export function xTickInterval(categoryCount: number): number {
  return Math.max(0, Math.ceil(categoryCount / 6) - 1);
}

const HOUR_MINUTE_FORMAT = new Intl.DateTimeFormat('en-US', {
  hour: '2-digit',
  minute: '2-digit',
});

export function fmtBucketLabel(iso: string, range: DecisionsRange): string {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  if (range === '24h') {
    return HOUR_MINUTE_FORMAT.format(d);
  }
  const mm = String(d.getMonth() + 1).padStart(2, '0');
  const dd = String(d.getDate()).padStart(2, '0');
  return `${mm}-${dd}`;
}

export function DecisionRangeButtons({
  range,
  onChange,
}: {
  range: DecisionsRange;
  onChange: (range: DecisionsRange) => void;
}) {
  return (
    <div className="flex gap-1">
      {(Object.keys(RANGE_WINDOW_SECONDS) as DecisionsRange[]).map((key) => (
        <button
          key={key}
          aria-pressed={range === key}
          type="button"
          onClick={() => onChange(key)}
          className={`rounded-md px-3 py-1.5 text-[12px] font-medium transition ${
            range === key
              ? 'bg-gray-900 text-white'
              : 'text-gray-500 hover:bg-gray-100 hover:text-gray-900'
          }`}
        >
          {key}
        </button>
      ))}
    </div>
  );
}

export function DecisionDisclosure({ title, children }: { title: string; children: ReactNode }) {
  const [open, setOpen] = useState(false);
  return (
    <div className="border-t border-gray-100">
      <button
        type="button"
        aria-expanded={open}
        onClick={() => setOpen(!open)}
        className="flex w-full items-center gap-2 bg-gray-50/70 px-4 py-2.5 text-left text-[13px] font-medium text-gray-800 transition hover:bg-gray-50"
      >
        <span aria-hidden className="text-[11px] text-gray-400">
          {open ? '▾' : '▸'}
        </span>
        {title}
      </button>
      {open && <div className="border-t border-gray-100">{children}</div>}
    </div>
  );
}
