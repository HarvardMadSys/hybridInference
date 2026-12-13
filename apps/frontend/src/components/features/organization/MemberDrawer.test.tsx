// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { MemberDrawer } from './MemberDrawer';

afterEach(cleanup);

function open(props: Partial<Parameters<typeof MemberDrawer>[0]> = {}) {
  const onClose = vi.fn();
  render(
    <MemberDrawer title="Lei Wang" subtitle="lei.wang@example.edu" onClose={onClose} {...props}>
      <button type="button">Set monthly limit</button>
      <button type="button">Remove from organization</button>
    </MemberDrawer>,
  );
  return { panel: screen.getByRole('dialog', { name: props.title ?? 'Lei Wang' }), onClose };
}

/** A click as a person makes it: the button goes down and up on the same element. */
function press(element: HTMLElement) {
  fireEvent.mouseDown(element);
  fireEvent.mouseUp(element);
  fireEvent.click(element);
}

describe('the panel of a member', () => {
  it('closes on Close, on Escape, and on a click on the dimmed list', () => {
    const { panel, onClose } = open();

    fireEvent.click(screen.getByRole('button', { name: 'Close' }));
    expect(onClose).toHaveBeenCalledTimes(1);

    fireEvent.keyDown(window, { key: 'Escape' });
    expect(onClose).toHaveBeenCalledTimes(2);

    press(panel.parentElement as HTMLElement);
    expect(onClose).toHaveBeenCalledTimes(3);
  });

  it('keeps Tab inside, from the last control to the first and back', () => {
    open();
    const close = screen.getByRole('button', { name: 'Close' });
    const last = screen.getByRole('button', { name: 'Remove from organization' });

    last.focus();
    fireEvent.keyDown(window, { key: 'Tab' });
    expect(close).toHaveFocus();

    fireEvent.keyDown(window, { key: 'Tab', shiftKey: true });
    expect(last).toHaveFocus();
  });

  it('brings a focus that left it back inside', () => {
    render(
      <>
        <button type="button">behind</button>
        <MemberDrawer title="Lei Wang" onClose={vi.fn()}>
          <button type="button">Set monthly limit</button>
        </MemberDrawer>
      </>,
    );
    screen.getByRole('button', { name: 'behind' }).focus();

    fireEvent.keyDown(window, { key: 'Tab' });

    expect(screen.getByRole('button', { name: 'Close' })).toHaveFocus();
  });

  it('leaves the keys to a confirmation that is open over it', () => {
    const { onClose } = open({ suspended: true });
    const last = screen.getByRole('button', { name: 'Remove from organization' });
    last.focus();

    // Escape closes the confirmation, not the panel under it.
    fireEvent.keyDown(window, { key: 'Escape' });
    expect(onClose).not.toHaveBeenCalled();

    // And the Tab order is the confirmation's.
    fireEvent.keyDown(window, { key: 'Tab' });
    expect(last).toHaveFocus();
  });
});
