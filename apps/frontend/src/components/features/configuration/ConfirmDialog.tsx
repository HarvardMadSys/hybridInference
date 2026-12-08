'use client';

import { useEffect, useId, useRef, useState, type ReactNode, type RefObject } from 'react';
import { createPortal } from 'react-dom';

/**
 * A modal confirmation: focus moves to Cancel when it opens and back to the
 * trigger when it closes, Escape and the backdrop cancel, and Tab stays inside.
 * Nothing closes it while `busy`, so a request in flight cannot lose its UI.
 */
export function ConfirmDialog({
  title,
  children,
  confirmLabel,
  cancelLabel = 'Cancel',
  busyLabel,
  tone = 'default',
  busy = false,
  confirmDisabled = false,
  error,
  initialFocusRef,
  onConfirm,
  onCancel,
}: {
  title: string;
  children: ReactNode;
  confirmLabel: string;
  /** What the dismissing button says; it never writes anything. */
  cancelLabel?: string;
  busyLabel?: string;
  tone?: 'default' | 'danger';
  busy?: boolean;
  /** Keep Confirm disabled, e.g. until a typed confirmation matches. */
  confirmDisabled?: boolean;
  /** Shown inside the dialog, so a failed confirm can be retried in place. */
  error?: string | null;
  /** An input to focus when this confirmation also collects a value. */
  initialFocusRef?: RefObject<HTMLElement>;
  onConfirm: () => void;
  onCancel: () => void;
}) {
  const titleId = useId();
  const bodyId = useId();
  const containerRef = useRef<HTMLDivElement>(null);
  const cancelRef = useRef<HTMLButtonElement>(null);
  const [consoleThemed] = useState(insideConsole);
  // The key handler is installed once; these keep it reading the latest props.
  const busyRef = useRef(busy);
  const onCancelRef = useRef(onCancel);
  useEffect(() => {
    busyRef.current = busy;
    onCancelRef.current = onCancel;
  });

  useEffect(() => {
    const restore = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    (initialFocusRef?.current ?? cancelRef.current)?.focus();
    return () => restore?.focus();
  }, [initialFocusRef]);

  useEffect(() => {
    const onKey = (event: globalThis.KeyboardEvent) => {
      if (event.key === 'Escape') {
        if (!busyRef.current) onCancelRef.current();
        return;
      }
      if (event.key !== 'Tab') return;
      const container = containerRef.current;
      if (!container) return;
      const focusables = container.querySelectorAll<HTMLElement>(
        'button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex="0"]',
      );
      if (focusables.length === 0) return;
      const first = focusables[0];
      const last = focusables[focusables.length - 1];
      const active = document.activeElement;
      if (event.shiftKey && (active === first || !container.contains(active))) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && active === last) {
        event.preventDefault();
        first.focus();
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, []);

  const confirmClass =
    tone === 'danger'
      ? 'bg-red-600 hover:bg-red-700 focus:ring-red-600 disabled:bg-red-300 disabled:text-red-900'
      : 'bg-gray-900 hover:bg-gray-700 focus:ring-gray-900 disabled:opacity-40';

  // Portaled out of the page: an ancestor with a transform (the admin tabs'
  // reveal animation) would otherwise become the backdrop's containing block
  // and leave a strip uncovered. `console-theme` keeps the console's dark
  // theme; auth and landing pages keep their own palette.
  if (typeof document === 'undefined') return null;
  return createPortal(
    <div className={consoleThemed ? 'console-theme' : undefined}>
      <div
        className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4"
        onClick={() => {
          if (!busy) onCancel();
        }}
      >
        <div
          ref={containerRef}
          role="dialog"
          aria-modal="true"
          aria-labelledby={titleId}
          aria-describedby={bodyId}
          className="flex max-h-[calc(100dvh-2rem)] w-full max-w-md flex-col overflow-hidden rounded-xl bg-white p-5 shadow-lg ring-1 ring-gray-200"
          onClick={(event) => event.stopPropagation()}
        >
          <h3 id={titleId} className="shrink-0 break-words text-[15px] font-semibold text-gray-900">
            {title}
          </h3>
          <div
            role="region"
            aria-label="Confirmation details"
            tabIndex={0}
            className="min-h-0 -mx-1 overflow-y-auto overscroll-contain px-1 py-0.5"
          >
            <div id={bodyId} className="mt-2 space-y-2 break-words text-[13px] text-gray-600">
              {children}
            </div>
            {error ? (
              <p
                className="mt-3 rounded-lg bg-red-50 px-3 py-2 text-[12px] text-red-700"
                role="alert"
              >
                {error}
              </p>
            ) : null}
          </div>
          <div className="mt-4 flex shrink-0 justify-end gap-2">
            <button
              ref={cancelRef}
              type="button"
              onClick={onCancel}
              disabled={busy}
              className="rounded-md border border-gray-200 bg-white px-3 py-1.5 text-[13px] font-medium text-gray-700 hover:bg-gray-50 disabled:opacity-40"
            >
              {cancelLabel}
            </button>
            <button
              type="button"
              onClick={onConfirm}
              disabled={busy || confirmDisabled}
              aria-busy={busy || undefined}
              className={`rounded-md px-3 py-1.5 text-[13px] font-medium text-white focus:outline-none focus:ring-2 focus:ring-offset-2 disabled:cursor-not-allowed ${confirmClass}`}
            >
              {busy ? (busyLabel ?? confirmLabel) : confirmLabel}
            </button>
          </div>
        </div>
      </div>
    </div>,
    document.body,
  );
}

function insideConsole(): boolean {
  return typeof document !== 'undefined' && document.querySelector('.console-theme') !== null;
}
