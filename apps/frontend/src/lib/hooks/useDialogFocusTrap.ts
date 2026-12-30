'use client';

import { useEffect, useRef, type RefObject } from 'react';

const DEFAULT_FOCUSABLE_SELECTOR =
  'a[href], button:not([disabled]), input:not([disabled]):not([type="hidden"]), select:not([disabled]), textarea:not([disabled]), summary, [tabindex]:not([tabindex="-1"])';

/**
 * Whether another modal (`[aria-modal="true"]`) sits above `container`: not
 * contained inside `container` (nor containing it) and appearing after
 * `container` in DOM order (e.g. a `ConfirmDialog` portaled to `document.body`
 * over an open route dialog).
 */
function hasModalAbove(container: HTMLElement): boolean {
  const modals = document.querySelectorAll<HTMLElement>('[aria-modal="true"]');
  for (const modal of modals) {
    if (container.contains(modal) || modal.contains(container)) continue;
    if (modal.closest('[hidden], [inert], [aria-hidden="true"]') !== null) continue;
    if ((container.compareDocumentPosition(modal) & Node.DOCUMENT_POSITION_FOLLOWING) !== 0) {
      return true;
    }
  }
  return false;
}

function isDisabledElement(el: HTMLElement): boolean {
  if (el.hasAttribute('disabled')) return true;
  if ('disabled' in el && Boolean((el as HTMLButtonElement).disabled)) return true;
  try {
    if (el.matches(':disabled')) return true;
  } catch {
    // Ignore environments where :disabled is unsupported on non-form elements.
  }
  return false;
}

function isElementHiddenOrInert(el: HTMLElement, stopAt?: HTMLElement | null): boolean {
  if (!el.isConnected) return true;
  let node: HTMLElement | null = el;
  while (node && node !== document.documentElement) {
    if (node.hidden || node.hasAttribute('hidden')) return true;
    if (node.inert || node.hasAttribute('inert')) return true;
    if (node.getAttribute('aria-hidden') === 'true') return true;
    if (node.style.display === 'none' || node.style.visibility === 'hidden') return true;
    const computed = window.getComputedStyle?.(node);
    if (computed && (computed.display === 'none' || computed.visibility === 'hidden')) {
      return true;
    }
    const parent: HTMLElement | null = node.parentElement;
    if (parent && parent.tagName === 'DETAILS' && !(parent as HTMLDetailsElement).open) {
      const firstSummary = Array.from(parent.children).find((child) => child.tagName === 'SUMMARY');
      if (node !== firstSummary) return true;
    }
    if (stopAt && node === stopAt) break;
    node = parent;
  }
  return false;
}

function isInitialFocusCandidate(
  el: HTMLElement | null | undefined,
  container: HTMLElement | null,
): el is HTMLElement {
  if (!el) return false;
  if (el instanceof HTMLInputElement && el.type === 'hidden') return false;
  if (isDisabledElement(el)) return false;
  return !isElementHiddenOrInert(el, container);
}

function getFocusableElements(container: HTMLElement, selector: string): HTMLElement[] {
  return Array.from(container.querySelectorAll<HTMLElement>(selector)).filter((el) => {
    if (el instanceof HTMLInputElement && el.type === 'hidden') return false;
    if (isDisabledElement(el)) return false;
    const rawTabIndex = el.getAttribute('tabindex');
    if (rawTabIndex !== null && Number.parseInt(rawTabIndex, 10) < 0) return false;
    return !isElementHiddenOrInert(el, container);
  });
}

function focusContainer(container: HTMLElement): void {
  if (!container.hasAttribute('tabindex') && container.tabIndex < 0) {
    container.tabIndex = -1;
  }
  container.focus();
}

function focusInitial(
  container: HTMLElement | null,
  requested: HTMLElement | null | undefined,
  focusableSelector: string,
): void {
  if (isInitialFocusCandidate(requested, container)) {
    requested.focus();
    return;
  }
  if (!container) return;
  const focusables = getFocusableElements(container, focusableSelector);
  if (focusables.length > 0) {
    focusables[0].focus();
    return;
  }
  focusContainer(container);
}

/**
 * Mark every sibling of `root` and its ancestors up to `document.body` as
 * `inert`, skipping elements already `inert` and elements that are or contain
 * another `[aria-modal="true"]` (such as a stacked `ConfirmDialog`).
 */
function applyBackgroundInert(root: HTMLElement): HTMLElement[] {
  const inerted: HTMLElement[] = [];
  let node: HTMLElement | null = root;
  while (node && node !== document.body && node !== document.documentElement) {
    const parent: HTMLElement | null = node.parentElement;
    if (!parent) break;
    for (const child of Array.from(parent.children)) {
      if (child === node || !(child instanceof HTMLElement)) continue;
      if (child.inert || child.hasAttribute('inert')) continue;
      if (
        child.matches('[aria-modal="true"]') ||
        child.querySelector('[aria-modal="true"]') !== null
      ) {
        continue;
      }
      child.inert = true;
      child.setAttribute('inert', '');
      inerted.push(child);
    }
    node = parent;
  }
  return inerted;
}

/**
 * Manage modal focus lifecycle: move focus into the dialog on open (and when
 * `focusKey` changes while open), optionally mark background ancestor-siblings
 * `inert`, clear `inert` before restoring focus to the original trigger on
 * close (unless focus has moved elsewhere by then), trap Tab/Shift+Tab cycling
 * inside `containerRef`, and invoke `onEscape` on Escape unless
 * `escapeDisabled` or another modal sits above it.
 */
export function useDialogFocusTrap({
  containerRef,
  inertContainerRef,
  open = true,
  escapeDisabled = false,
  focusableSelector = DEFAULT_FOCUSABLE_SELECTOR,
  focusKey,
  getInitialFocus,
  getRestoreFocus,
  staysOnScreen,
  onEscape,
}: {
  containerRef: RefObject<HTMLElement | null>;
  /**
   * Outermost element belonging to this dialog (e.g. its backdrop wrapper).
   * When set, background siblings up to `document.body` become `inert` while
   * `open` and are un-inerted before focus is restored on close.
   */
  inertContainerRef?: RefObject<HTMLElement | null>;
  open?: boolean;
  escapeDisabled?: boolean;
  focusableSelector?: string;
  /** Re-apply initial focus when this value changes while open (e.g. a swapped ref). */
  focusKey?: unknown;
  getInitialFocus: () => HTMLElement | null | undefined;
  /**
   * Explicit element to restore focus to on close when the trigger may already
   * have been blurred (e.g. disabled in the same commit that opened the
   * dialog). Falls back to `document.activeElement` captured on open.
   */
  getRestoreFocus?: () => HTMLElement | null | undefined;
  /**
   * Asked when `open` turns false: whether the dialog is still shown, no longer
   * as a modal (a drawer that became a side panel). Focus then stays put.
   * Runs before the new render's effects, so read live state, not props.
   */
  staysOnScreen?: () => boolean;
  onEscape: () => void;
}): void {
  const escapeDisabledRef = useRef(escapeDisabled);
  const onEscapeRef = useRef(onEscape);
  const getInitialFocusRef = useRef(getInitialFocus);
  const getRestoreFocusRef = useRef(getRestoreFocus);
  const staysOnScreenRef = useRef(staysOnScreen);
  const lastFocusedRef = useRef<HTMLElement | null>(null);
  const wasEscapeDisabledRef = useRef(escapeDisabled);

  useEffect(() => {
    escapeDisabledRef.current = escapeDisabled;
    onEscapeRef.current = onEscape;
    getInitialFocusRef.current = getInitialFocus;
    getRestoreFocusRef.current = getRestoreFocus;
    staysOnScreenRef.current = staysOnScreen;
  });

  useEffect(() => {
    if (!open) return;
    const explicitRestore = getRestoreFocusRef.current?.();
    const restore =
      explicitRestore instanceof HTMLElement
        ? explicitRestore
        : document.activeElement instanceof HTMLElement
          ? document.activeElement
          : null;
    const inerted = inertContainerRef?.current
      ? applyBackgroundInert(inertContainerRef.current)
      : [];
    const container = containerRef.current;
    const onFocusIn = (event: FocusEvent) => {
      if (event.target instanceof HTMLElement && event.target !== container) {
        lastFocusedRef.current = event.target;
      }
    };
    container?.addEventListener('focusin', onFocusIn);
    return () => {
      container?.removeEventListener('focusin', onFocusIn);
      lastFocusedRef.current = null;
      for (const el of inerted) {
        el.inert = false;
        el.removeAttribute('inert');
      }
      if (staysOnScreenRef.current?.()) return;
      // Whatever closed the dialog may have moved focus on already (a control
      // behind it that puts the user in a field): leave it there.
      const active = document.activeElement;
      const movedOn = active && active !== document.body && !container?.contains(active);
      if (!movedOn && restore?.isConnected) {
        restore.focus();
      }
    };
  }, [open, containerRef, inertContainerRef]);

  useEffect(() => {
    if (!open) return;
    const container = containerRef.current;
    if (container && hasModalAbove(container)) return;
    focusInitial(container, getInitialFocusRef.current(), focusableSelector);
  }, [open, focusKey, containerRef, focusableSelector]);

  // Recover focus inside this dialog when a nested modal or busy lock clears
  // (e.g. a Save button disabled while in-flight blurred focus to document.body
  // before a stacked ConfirmDialog opened and was later cancelled).
  useEffect(() => {
    const wasDisabled = wasEscapeDisabledRef.current;
    wasEscapeDisabledRef.current = escapeDisabled;
    if (!open || !wasDisabled || escapeDisabled) return;
    const container = containerRef.current;
    if (!container || hasModalAbove(container)) return;
    const active = document.activeElement;
    if (active instanceof Node && container.contains(active) && active !== container) return;
    const last = lastFocusedRef.current;
    if (isInitialFocusCandidate(last, container) && container.contains(last)) {
      last.focus();
      return;
    }
    focusInitial(container, getInitialFocusRef.current(), focusableSelector);
  }, [open, escapeDisabled, containerRef, focusableSelector]);

  useEffect(() => {
    if (!open) return;
    const onKey = (event: globalThis.KeyboardEvent) => {
      const container = containerRef.current;
      if (container && hasModalAbove(container)) return;
      if (event.key === 'Escape') {
        if (event.defaultPrevented) return;
        if (!escapeDisabledRef.current) onEscapeRef.current();
        return;
      }
      if (event.key !== 'Tab') return;
      if (!container) return;
      const focusables = getFocusableElements(container, focusableSelector);
      if (focusables.length === 0) {
        event.preventDefault();
        focusContainer(container);
        return;
      }
      const first = focusables[0];
      const last = focusables[focusables.length - 1];
      const active = document.activeElement;
      const inside = active instanceof Node && container.contains(active);
      if (event.shiftKey) {
        if (!inside || active === first || active === container) {
          event.preventDefault();
          last.focus();
        }
      } else if (!inside || active === last || (active === container && first !== container)) {
        event.preventDefault();
        first.focus();
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [containerRef, focusableSelector, open]);
}
