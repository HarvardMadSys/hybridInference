// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { createRef } from 'react';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { ConfirmDialog } from './ConfirmDialog';

afterEach(cleanup);

describe('ConfirmDialog', () => {
  it('keeps Cancel as the initial focus and includes scrollable details in the focus loop', () => {
    const onConfirm = vi.fn();
    const onCancel = vi.fn();
    render(
      <ConfirmDialog
        title="Save configuration changes?"
        confirmLabel="Save"
        onConfirm={onConfirm}
        onCancel={onCancel}
      >
        <p>A long configuration change to review before saving.</p>
      </ConfirmDialog>,
    );

    const cancel = screen.getByRole('button', { name: 'Cancel' });
    const save = screen.getByRole('button', { name: 'Save' });
    const details = screen.getByRole('region', { name: 'Confirmation details' });
    expect(cancel).toHaveFocus();

    // A keyboard user can reach and scroll the details instead of being
    // trapped between the two action buttons.
    save.focus();
    fireEvent.keyDown(save, { key: 'Tab' });
    expect(details).toHaveFocus();
    fireEvent.keyDown(details, { key: 'Tab', shiftKey: true });
    expect(save).toHaveFocus();

    // Reading details must not submit, and Escape still cancels from there.
    details.focus();
    fireEvent.keyDown(details, { key: 'Escape' });
    expect(onConfirm).not.toHaveBeenCalled();
    expect(onCancel).toHaveBeenCalledOnce();
  });

  it.each([
    ['inside the console', true],
    ['on a page outside it', false],
  ])('takes the console theme only when opened %s', (_where, inConsole) => {
    const page = (open: boolean) => (
      <div className={inConsole ? 'console-theme' : undefined}>
        {open ? (
          <ConfirmDialog title="Confirm?" confirmLabel="OK" onConfirm={vi.fn()} onCancel={vi.fn()}>
            <p>Body</p>
          </ConfirmDialog>
        ) : null}
      </div>
    );
    const { rerender } = render(page(false));
    rerender(page(true));
    const themed = screen.getByRole('dialog').closest('.console-theme');
    expect(themed !== null).toBe(inConsole);
  });

  it('moves focus when initialFocusRef changes while open and restores the trigger on close', () => {
    const refA = createRef<HTMLInputElement>();
    const refB = createRef<HTMLInputElement>();

    function Harness({ open, target }: { open: boolean; target: 'a' | 'b' }) {
      return (
        <div>
          <button type="button">Open dialog</button>
          {open ? (
            <ConfirmDialog
              title="Confirm?"
              confirmLabel="OK"
              initialFocusRef={target === 'a' ? refA : refB}
              onConfirm={vi.fn()}
              onCancel={vi.fn()}
            >
              {target === 'a' ? (
                <input key="a" ref={refA} aria-label="Input A" />
              ) : (
                <input key="b" ref={refB} aria-label="Input B" />
              )}
            </ConfirmDialog>
          ) : null}
        </div>
      );
    }

    const { rerender } = render(<Harness open={false} target="a" />);
    const trigger = screen.getByRole('button', { name: 'Open dialog' });
    trigger.focus();
    expect(trigger).toHaveFocus();

    rerender(<Harness open={true} target="a" />);
    const inputA = screen.getByLabelText('Input A');
    expect(inputA).toHaveFocus();

    rerender(<Harness open={true} target="b" />);
    const inputB = screen.getByLabelText('Input B');
    expect(inputB).not.toBe(inputA);
    expect(inputB).toHaveFocus();

    rerender(<Harness open={false} target="b" />);
    expect(trigger).toHaveFocus();
  });
});
