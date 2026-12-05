'use client';

import type { ReactNode } from 'react';

export interface ChartTooltipRow {
  label: ReactNode;
  value: ReactNode;
  /** The series mark, drawn beside neutral text. */
  color?: string;
}

/**
 * The tooltip of the analytics charts. It draws on the console surface in both
 * themes, so its text keeps the theme's foreground contrast instead of taking
 * the slice's colour; the series colour moves to a swatch beside the text.
 */
export function ChartTooltipCard({ title, rows }: { title?: ReactNode; rows: ChartTooltipRow[] }) {
  return (
    <div className="min-w-[9rem] max-w-[16rem] rounded-lg border border-gray-200 bg-white px-3 py-2 text-[12px] text-gray-900 shadow-sm">
      {title != null && <div className="mb-1 font-medium text-gray-700">{title}</div>}
      <div className="space-y-1">
        {rows.map((row, index) => (
          <div key={index} className="flex items-center gap-2">
            {row.color ? (
              <span
                aria-hidden="true"
                className="h-2 w-2 shrink-0 rounded-full"
                style={{ backgroundColor: row.color }}
              />
            ) : null}
            <span className="min-w-0 flex-1 text-gray-600">{row.label}</span>
            <span className="shrink-0 font-medium tabular-nums text-gray-900">{row.value}</span>
          </div>
        ))}
      </div>
    </div>
  );
}
