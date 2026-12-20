'use client';

import { useEffect, useRef, type RefObject } from 'react';

/**
 * Manage modal focus lifecycle: move focus into the dialog on open (and when
 * `focusKey` changes while open), restore focus to the original trigger on
 * close, trap Tab cycling inside `containerRef`, and invoke `onEscape` on
 * Escape unless `escapeDisabled`.
 */
export function useDialogFocusTrap({
  containerRef,
  open = true,
  escapeDisabled = false,
  focusableSelector,
  focusKey,
  getInitialFocus,
  onEscape,
}: {
  containerRef: RefObject<HTMLElement | null>;
  open?: boolean;
  escapeDisabled?: boolean;
  focusableSelector: string;
  /** Re-apply initial focus when this value changes while open (e.g. a swapped ref). */
  focusKey?: unknown;
  getInitialFocus: () => HTMLElement | null | undefined;
  onEscape: () => void;
}): void {
  const escapeDisabledRef = useRef(escapeDisabled);
  const onEscapeRef = useRef(onEscape);
  const getInitialFocusRef = useRef(getInitialFocus);

  useEffect(() => {
    escapeDisabledRef.current = escapeDisabled;
    onEscapeRef.current = onEscape;
    getInitialFocusRef.current = getInitialFocus;
  });

  useEffect(() => {
    if (!open) return;
    const restore = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    return () => restore?.focus();
  }, [open]);

  useEffect(() => {
    if (!open) return;
    getInitialFocusRef.current()?.focus();
  }, [open, focusKey]);

  useEffect(() => {
    if (!open) return;
    const onKey = (event: globalThis.KeyboardEvent) => {
      if (event.key === 'Escape') {
        if (!escapeDisabledRef.current) onEscapeRef.current();
        return;
      }
      if (event.key !== 'Tab') return;
      const container = containerRef.current;
      if (!container) return;
      const focusables = container.querySelectorAll<HTMLElement>(focusableSelector);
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
  }, [containerRef, focusableSelector, open]);
}
