'use client';

import { useId, useState } from 'react';

import { useT } from '@/components/providers/useT';

/**
 * Parses what the reader typed into a zero-based page inside `pageCount`
 * pages, or null when it is not a whole number. A number past either end goes
 * to the first or last page rather than being refused.
 */
export function parseJumpTarget(raw: string, pageCount: number): number | null {
  const trimmed = raw.trim();
  if (!/^\d+$/.test(trimmed)) return null;
  const n = Number.parseInt(trimmed, 10);
  return Math.min(Math.max(1, n), Math.max(1, pageCount)) - 1;
}

/**
 * "Go to page [ n ] Go" for a paged table, so a reader can reach page n
 * without pressing Next n−1 times. Enter in the box does the same as Go.
 * Renders nothing when there is only one page.
 */
export function PageJump({
  pageCount,
  onPageChange,
  disabled = false,
}: {
  pageCount: number;
  /** Called with the zero-based page. */
  onPageChange: (page: number) => void;
  disabled?: boolean;
}) {
  const t = useT();
  const inputId = useId();
  const [value, setValue] = useState('');
  if (pageCount < 2) return null;

  const jump = (): void => {
    const target = parseJumpTarget(value, pageCount);
    if (target === null) return;
    onPageChange(target);
    setValue('');
  };

  return (
    <div className="flex items-center gap-1.5">
      <label htmlFor={inputId} className="whitespace-nowrap text-gray-500">
        {t('common.pager.jump_label', 'Go to page')}
      </label>
      <input
        id={inputId}
        type="number"
        min={1}
        max={pageCount}
        step={1}
        inputMode="numeric"
        value={value}
        disabled={disabled}
        onChange={(e) => setValue(e.target.value)}
        onKeyDown={(e) => {
          if (e.key === 'Enter') {
            e.preventDefault();
            jump();
          }
        }}
        className="w-16 rounded-md border border-gray-200 px-2 py-1 text-center text-[13px] tabular-nums text-gray-900 focus:border-gray-400 focus:outline-none disabled:opacity-40"
        aria-label={t('common.pager.jump_input', 'Page number to go to')}
      />
      <button
        type="button"
        onClick={jump}
        disabled={disabled || value.trim() === ''}
        className="rounded-md border border-gray-200 px-2.5 py-1 text-[13px] font-medium text-gray-700 transition hover:bg-gray-50 disabled:cursor-not-allowed disabled:opacity-40"
      >
        {t('common.pager.go', 'Go')}
      </button>
    </div>
  );
}
