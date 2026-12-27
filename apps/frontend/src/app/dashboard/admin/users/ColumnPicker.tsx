'use client';

import { useEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { useReports } from '@/report-ui/useReports';
import { useMoney } from '@/lib/hooks/useMoney';
import { popoverContainer, useAnchoredPopover } from '@/components/ui/anchoredPopover';
import { COLUMN_GROUPS, type ColumnId } from './lib/columns';

interface ColumnPickerProps {
  hidden: ColumnId[];
  onChange: (hidden: ColumnId[]) => void;
}

/** "Columns" menu: checkboxes for the optional metric columns, by group. */
export function ColumnPicker({ hidden, onChange }: ColumnPickerProps) {
  const money = useMoney();
  const { automation } = useReports();
  const hiddenCount = hidden.filter((id) => id !== 'automation' || automation).length;
  const [open, setOpen] = useState(false);
  const [container, setContainer] = useState<HTMLElement | null>(null);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const menuRef = useRef<HTMLDivElement>(null);
  const menuStyle = useAnchoredPopover(open, triggerRef, menuRef, {
    width: 224,
    maxHeight: 560,
    preferredHeight: 240,
  });

  const show = () => {
    setContainer(popoverContainer(triggerRef.current));
    setOpen(true);
  };

  // Close on an outside click or Escape.
  useEffect(() => {
    if (!open) return;
    const onDown = (e: MouseEvent) => {
      const target = e.target as Node;
      if (triggerRef.current?.contains(target) || menuRef.current?.contains(target)) return;
      setOpen(false);
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setOpen(false);
    };
    document.addEventListener('mousedown', onDown);
    document.addEventListener('keydown', onKey);
    return () => {
      document.removeEventListener('mousedown', onDown);
      document.removeEventListener('keydown', onKey);
    };
  }, [open]);

  const toggle = (id: ColumnId) =>
    onChange(hidden.includes(id) ? hidden.filter((h) => h !== id) : [...hidden, id]);

  return (
    <div className="relative">
      <button
        ref={triggerRef}
        type="button"
        onClick={() => (open ? setOpen(false) : show())}
        aria-expanded={open}
        aria-haspopup="true"
        className={`inline-flex h-8 items-center gap-1.5 rounded-md border px-2.5 text-[12px] font-medium transition ${
          open || hiddenCount > 0
            ? 'border-gray-300 bg-white text-gray-900'
            : 'border-gray-200 bg-white text-gray-600 hover:text-gray-900'
        }`}
      >
        <svg className="h-3.5 w-3.5" viewBox="0 0 20 20" fill="currentColor" aria-hidden="true">
          <path d="M2 4.75A.75.75 0 012.75 4h14.5a.75.75 0 010 1.5H2.75A.75.75 0 012 4.75zM2 10a.75.75 0 01.75-.75h14.5a.75.75 0 010 1.5H2.75A.75.75 0 012 10zm0 5.25a.75.75 0 01.75-.75h14.5a.75.75 0 010 1.5H2.75A.75.75 0 012 15.25z" />
        </svg>
        Columns
        {hiddenCount > 0 && (
          <span className="rounded-full bg-gray-100 px-1.5 text-[10px] font-semibold tabular-nums text-gray-600">
            {hiddenCount} hidden
          </span>
        )}
      </button>
      {open &&
        container &&
        createPortal(
          <div
            ref={menuRef}
            role="menu"
            aria-label="Columns"
            style={menuStyle}
            className="z-50 overflow-y-auto rounded-lg border border-gray-200 bg-white p-2 shadow-lg"
          >
            {COLUMN_GROUPS.map((group) => (
              <div
                key={group.label === 'Spend (USD)' ? `Spend (${money.currency})` : group.label}
                className="py-1"
              >
                <div className="px-2 pb-1 text-[10px] font-semibold uppercase tracking-wider text-gray-500">
                  {group.label === 'Spend (USD)' ? `Spend (${money.currency})` : group.label}
                </div>
                {group.columns
                  .filter((col) => col.id !== 'automation' || automation)
                  .map((col) => (
                    <label
                      key={col.id}
                      className="flex cursor-pointer items-center gap-2 rounded px-2 py-1 text-[13px] text-gray-700 hover:bg-gray-50"
                    >
                      <input
                        type="checkbox"
                        checked={!hidden.includes(col.id)}
                        onChange={() => toggle(col.id)}
                      />
                      {col.label}
                    </label>
                  ))}
              </div>
            ))}
            <div className="mt-1 border-t border-gray-100 px-2 pt-2">
              <button
                type="button"
                onClick={() => onChange([])}
                disabled={hiddenCount === 0}
                className="text-[12px] font-medium text-gray-500 transition hover:text-gray-900 disabled:opacity-40"
              >
                Show all columns
              </button>
            </div>
          </div>,
          container,
        )}
    </div>
  );
}
