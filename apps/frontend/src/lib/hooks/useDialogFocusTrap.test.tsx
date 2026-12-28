import '@testing-library/jest-dom/vitest';
import { useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { useDialogFocusTrap } from './useDialogFocusTrap';

afterEach(cleanup);

const SELECTOR =
  'a[href], button:not([disabled]), input:not([disabled]):not([type="hidden"]), select:not([disabled]), textarea:not([disabled]), summary, [tabindex]:not([tabindex="-1"])';

function setInertRef(el: HTMLElement | null) {
  if (!el) return;
  el.inert = true;
  el.setAttribute('inert', '');
}

describe('useDialogFocusTrap', () => {
  it('moves initial focus into the dialog and falls back when requested focus is null or disabled', () => {
    function Harness({ mode }: { mode: 'explicit' | 'disabled' | 'null' | 'empty' }) {
      const containerRef = useRef<HTMLDivElement>(null);
      const explicitRef = useRef<HTMLInputElement>(null);
      const disabledRef = useRef<HTMLButtonElement>(null);

      useDialogFocusTrap({
        containerRef,
        focusableSelector: SELECTOR,
        getInitialFocus: () =>
          mode === 'explicit'
            ? explicitRef.current
            : mode === 'disabled'
              ? disabledRef.current
              : null,
        onEscape: vi.fn(),
      });

      return (
        <div ref={containerRef} role="dialog" aria-modal="true" tabIndex={-1}>
          {mode !== 'empty' && (
            <>
              <button ref={disabledRef} type="button" disabled>
                Disabled
              </button>
              <button type="button" hidden>
                Hidden attr
              </button>
              <button type="button" style={{ display: 'none' }}>
                Display none
              </button>
              <button type="button" style={{ visibility: 'hidden' }}>
                Visibility hidden
              </button>
              <div aria-hidden="true">
                <button type="button">Aria hidden</button>
              </div>
              <div ref={setInertRef}>
                <button type="button">Inert child</button>
              </div>
              <input type="hidden" value="secret" />
              <button type="button">First enabled</button>
              <input ref={explicitRef} aria-label="Target input" />
            </>
          )}
        </div>
      );
    }

    const { unmount } = render(<Harness mode="explicit" />);
    expect(screen.getByLabelText('Target input')).toHaveFocus();
    unmount();

    const r2 = render(<Harness mode="disabled" />);
    expect(screen.getByRole('button', { name: 'First enabled' })).toHaveFocus();
    r2.unmount();

    const r3 = render(<Harness mode="null" />);
    expect(screen.getByRole('button', { name: 'First enabled' })).toHaveFocus();
    r3.unmount();

    const r4 = render(<Harness mode="empty" />);
    const dialog = screen.getByRole('dialog');
    expect(dialog).toHaveFocus();
    const tabEvent = new KeyboardEvent('keydown', { key: 'Tab', bubbles: true, cancelable: true });
    window.dispatchEvent(tabEvent);
    expect(tabEvent.defaultPrevented).toBe(true);
    expect(dialog).toHaveFocus();
    r4.unmount();
  });

  it('traps Tab and Shift+Tab inside the dialog, including when focus starts outside or on container', () => {
    function Harness() {
      const containerRef = useRef<HTMLDivElement>(null);
      useDialogFocusTrap({
        containerRef,
        focusableSelector: SELECTOR,
        getInitialFocus: () => null,
        onEscape: vi.fn(),
      });
      return (
        <div>
          <button type="button">Outside button</button>
          <div ref={containerRef} role="dialog" aria-modal="true" tabIndex={-1}>
            <button type="button">First</button>
            <details>
              <summary>Details summary</summary>
              <button type="button">Inside closed details</button>
            </details>
            <button type="button">Last</button>
            <button type="button" disabled>
              Trailing disabled
            </button>
            <div style={{ display: 'none' }}>
              <button type="button">Trailing hidden</button>
            </div>
          </div>
        </div>
      );
    }

    render(<Harness />);
    const outside = screen.getByRole('button', { name: 'Outside button' });
    const dialog = screen.getByRole('dialog');
    const first = screen.getByRole('button', { name: 'First' });
    const last = screen.getByRole('button', { name: 'Last' });

    expect(first).toHaveFocus();

    // Shift+Tab from first wraps to last (skipping trailing disabled/hidden).
    fireEvent.keyDown(window, { key: 'Tab', shiftKey: true });
    expect(last).toHaveFocus();

    // Forward Tab from last wraps to first.
    fireEvent.keyDown(window, { key: 'Tab' });
    expect(first).toHaveFocus();

    // Shift+Tab from container itself wraps to last.
    act(() => dialog.focus());
    expect(dialog).toHaveFocus();
    fireEvent.keyDown(window, { key: 'Tab', shiftKey: true });
    expect(last).toHaveFocus();

    // Forward Tab when focus is outside container wraps back to first.
    act(() => outside.focus());
    expect(outside).toHaveFocus();
    fireEvent.keyDown(window, { key: 'Tab' });
    expect(first).toHaveFocus();

    // Shift+Tab when focus is outside container wraps back to last.
    act(() => outside.focus());
    expect(outside).toHaveFocus();
    fireEvent.keyDown(window, { key: 'Tab', shiftKey: true });
    expect(last).toHaveFocus();
  });

  it('sets ancestor-sibling inert on open, preserves pre-inert siblings, skips other modals, and clears inert BEFORE restoring focus', () => {
    const events: string[] = [];

    function Harness() {
      const [open, setOpen] = useState(false);
      const overlayRef = useRef<HTMLDivElement>(null);
      const dialogRef = useRef<HTMLDivElement>(null);

      useDialogFocusTrap({
        open,
        containerRef: dialogRef,
        inertContainerRef: overlayRef,
        focusableSelector: SELECTOR,
        getInitialFocus: () => dialogRef.current?.querySelector('button'),
        onEscape: () => setOpen(false),
      });

      return (
        <div data-testid="app-root">
          <aside data-testid="sidebar">Sidebar</aside>
          <main data-testid="main">
            <div data-testid="bg-panel">
              <button type="button" onClick={() => setOpen(true)}>
                Open dialog
              </button>
            </div>
            <div data-testid="pre-inert" ref={setInertRef}>
              Already inert
            </div>
            <div data-testid="other-modal-wrapper">
              <div role="dialog" aria-modal="true" aria-label="Other modal">
                Other modal
              </div>
            </div>
            {open && (
              <div ref={overlayRef} data-testid="overlay">
                <div
                  ref={dialogRef}
                  role="dialog"
                  aria-modal="true"
                  aria-label="Main dialog"
                  tabIndex={-1}
                >
                  <button type="button" onClick={() => setOpen(false)}>
                    Close dialog
                  </button>
                </div>
              </div>
            )}
          </main>
        </div>
      );
    }

    render(<Harness />);
    const trigger = screen.getByRole('button', { name: 'Open dialog' });
    const sidebar = screen.getByTestId('sidebar');
    const bgPanel = screen.getByTestId('bg-panel');
    const preInert = screen.getByTestId('pre-inert');
    const otherModalWrapper = screen.getByTestId('other-modal-wrapper');

    // Verify cleanup ordering: inert must already be cleared before restore.focus() runs.
    const origFocus = trigger.focus.bind(trigger);
    trigger.focus = () => {
      events.push(
        `restore:bgPanelInert=${bgPanel.inert || bgPanel.hasAttribute('inert')},sidebarInert=${sidebar.inert || sidebar.hasAttribute('inert')}`,
      );
      origFocus();
    };

    act(() => origFocus());
    expect(trigger).toHaveFocus();

    fireEvent.click(trigger);

    expect(screen.getByRole('button', { name: 'Close dialog' })).toHaveFocus();
    expect(bgPanel.inert).toBe(true);
    expect(bgPanel.hasAttribute('inert')).toBe(true);
    expect(sidebar.inert).toBe(true);
    expect(sidebar.hasAttribute('inert')).toBe(true);
    expect(preInert.hasAttribute('inert')).toBe(true);
    expect(otherModalWrapper.inert).toBe(false);
    expect(otherModalWrapper.hasAttribute('inert')).toBe(false);

    // Close via Escape; inert must be cleared BEFORE trigger.focus() runs.
    fireEvent.keyDown(window, { key: 'Escape' });

    expect(bgPanel.inert).toBe(false);
    expect(bgPanel.hasAttribute('inert')).toBe(false);
    expect(sidebar.inert).toBe(false);
    expect(sidebar.hasAttribute('inert')).toBe(false);
    // Pre-existing inert element stays inert.
    expect(preInert.hasAttribute('inert')).toBe(true);
    expect(events).toEqual(['restore:bgPanelInert=false,sidebarInert=false']);
    expect(trigger).toHaveFocus();
  });

  it('yields Tab and Escape to a stacked top-most aria-modal dialog and regains control after it closes', () => {
    const onLowerEscape = vi.fn();
    const onUpperEscape = vi.fn();

    function UpperModal({ onClose }: { onClose: () => void }) {
      const containerRef = useRef<HTMLDivElement>(null);
      useDialogFocusTrap({
        containerRef,
        focusableSelector: SELECTOR,
        getInitialFocus: () => containerRef.current?.querySelector('button'),
        onEscape: () => {
          onUpperEscape();
          onClose();
        },
      });
      return createPortal(
        <div ref={containerRef} role="dialog" aria-modal="true" aria-label="Upper" tabIndex={-1}>
          <button type="button">Upper first</button>
          <button type="button">Upper last</button>
        </div>,
        document.body,
      );
    }

    function Harness() {
      const [lowerOpen, setLowerOpen] = useState(true);
      const [upperOpen, setUpperOpen] = useState(false);
      const overlayRef = useRef<HTMLDivElement>(null);
      const containerRef = useRef<HTMLDivElement>(null);

      useDialogFocusTrap({
        open: lowerOpen,
        containerRef,
        inertContainerRef: overlayRef,
        focusableSelector: SELECTOR,
        getInitialFocus: () => containerRef.current?.querySelector('button'),
        onEscape: () => {
          onLowerEscape();
          setLowerOpen(false);
        },
      });

      return (
        <div>
          <div data-testid="background">Background</div>
          {lowerOpen && (
            <div ref={overlayRef}>
              <div
                ref={containerRef}
                role="dialog"
                aria-modal="true"
                aria-label="Lower"
                tabIndex={-1}
              >
                <button type="button" onClick={() => setUpperOpen(true)}>
                  Lower first
                </button>
                <button type="button">Lower last</button>
              </div>
            </div>
          )}
          {upperOpen && <UpperModal onClose={() => setUpperOpen(false)} />}
        </div>
      );
    }

    render(<Harness />);
    const lowerFirst = screen.getByRole('button', { name: 'Lower first' });
    const lowerLast = screen.getByRole('button', { name: 'Lower last' });
    expect(lowerFirst).toHaveFocus();

    // Open stacked upper modal on top of the open lower modal.
    fireEvent.click(lowerFirst);
    const upperFirst = screen.getByRole('button', { name: 'Upper first' });
    const upperLast = screen.getByRole('button', { name: 'Upper last' });

    // Upper modal is not inert and owns focus + Tab trapping.
    expect(upperFirst.closest('[inert]')).toBeNull();
    expect(upperFirst).toHaveFocus();

    fireEvent.keyDown(window, { key: 'Tab', shiftKey: true });
    expect(upperLast).toHaveFocus();
    fireEvent.keyDown(window, { key: 'Tab' });
    expect(upperFirst).toHaveFocus();

    // Escape closes ONLY the upper modal and restores focus to Lower first.
    fireEvent.keyDown(window, { key: 'Escape' });
    expect(onUpperEscape).toHaveBeenCalledOnce();
    expect(onLowerEscape).not.toHaveBeenCalled();
    expect(screen.queryByRole('dialog', { name: 'Upper' })).not.toBeInTheDocument();
    expect(screen.getByRole('dialog', { name: 'Lower' })).toBeInTheDocument();
    expect(lowerFirst).toHaveFocus();

    // Lower modal regains Tab trapping and Escape handling.
    act(() => lowerLast.focus());
    fireEvent.keyDown(window, { key: 'Tab' });
    expect(lowerFirst).toHaveFocus();

    fireEvent.keyDown(window, { key: 'Escape' });
    expect(onLowerEscape).toHaveBeenCalledOnce();
    expect(screen.queryByRole('dialog', { name: 'Lower' })).not.toBeInTheDocument();
  });

  it('does not steal initial focus from an already-stacked top-most modal mounted in the same render', () => {
    function UpperModal() {
      const containerRef = useRef<HTMLDivElement>(null);
      useDialogFocusTrap({
        containerRef,
        focusableSelector: SELECTOR,
        getInitialFocus: () => containerRef.current?.querySelector('button'),
        onEscape: vi.fn(),
      });
      return createPortal(
        <div ref={containerRef} role="dialog" aria-modal="true" aria-label="Upper" tabIndex={-1}>
          <button type="button">Upper button</button>
        </div>,
        document.body,
      );
    }

    function Harness() {
      const containerRef = useRef<HTMLDivElement>(null);
      useDialogFocusTrap({
        containerRef,
        focusableSelector: SELECTOR,
        getInitialFocus: () => containerRef.current?.querySelector('button'),
        onEscape: vi.fn(),
      });
      return (
        <div>
          <div ref={containerRef} role="dialog" aria-modal="true" aria-label="Lower" tabIndex={-1}>
            <button type="button">Lower button</button>
          </div>
          <UpperModal />
        </div>
      );
    }

    render(<Harness />);
    expect(screen.getByRole('button', { name: 'Upper button' })).toHaveFocus();
  });

  it('recovers focus inside the dialog when escapeDisabled clears after focus dropped to document.body', () => {
    function Harness({ locked }: { locked: boolean }) {
      const containerRef = useRef<HTMLDivElement>(null);
      const firstRef = useRef<HTMLButtonElement>(null);
      useDialogFocusTrap({
        containerRef,
        escapeDisabled: locked,
        focusableSelector: SELECTOR,
        getInitialFocus: () => firstRef.current,
        onEscape: vi.fn(),
      });
      return (
        <div ref={containerRef} role="dialog" aria-modal="true" tabIndex={-1}>
          <button ref={firstRef} type="button" disabled={locked}>
            First
          </button>
          <button type="button" disabled={locked}>
            Save
          </button>
        </div>
      );
    }

    const { rerender } = render(<Harness locked={false} />);
    const save = screen.getByRole('button', { name: 'Save' });
    act(() => save.focus());
    expect(save).toHaveFocus();

    // Locking disables controls and simulates browser blur to document.body.
    act(() => save.blur());
    rerender(<Harness locked={true} />);
    expect(document.body).toHaveFocus();

    // Unlocking recovers focus to the last focused control inside the dialog.
    rerender(<Harness locked={false} />);
    expect(save).toHaveFocus();
  });
});
