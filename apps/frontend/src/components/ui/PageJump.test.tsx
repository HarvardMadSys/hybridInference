// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { PageJump, parseJumpTarget } from './PageJump';

afterEach(cleanup);

describe('parseJumpTarget', () => {
  it('turns a one-based page into a zero-based one', () => {
    expect(parseJumpTarget('3', 10)).toBe(2);
    expect(parseJumpTarget(' 7 ', 10)).toBe(6);
  });

  it('goes to the first or last page for a number past either end', () => {
    expect(parseJumpTarget('0', 10)).toBe(0);
    expect(parseJumpTarget('99', 10)).toBe(9);
  });

  it('refuses anything that is not a whole number', () => {
    expect(parseJumpTarget('', 10)).toBeNull();
    expect(parseJumpTarget('abc', 10)).toBeNull();
    expect(parseJumpTarget('2.5', 10)).toBeNull();
    expect(parseJumpTarget('-3', 10)).toBeNull();
  });
});

describe('PageJump', () => {
  const box = () => screen.getByRole('spinbutton', { name: 'Go to page' });

  it('renders nothing for a single page', () => {
    const { container } = render(<PageJump pageCount={1} onPageChange={vi.fn()} />);
    expect(container).toBeEmptyDOMElement();
  });

  it('goes to the typed page with the Go button and clears the box', () => {
    const onPageChange = vi.fn();
    render(<PageJump pageCount={12} onPageChange={onPageChange} />);
    expect(screen.getByRole('button', { name: 'Go' })).toBeDisabled();
    fireEvent.change(box(), { target: { value: '8' } });
    fireEvent.click(screen.getByRole('button', { name: 'Go' }));
    expect(onPageChange).toHaveBeenCalledWith(7);
    expect(box()).toHaveValue(null);
  });

  it('goes to the typed page on Enter, clamped to the last page', () => {
    const onPageChange = vi.fn();
    render(<PageJump pageCount={4} onPageChange={onPageChange} />);
    fireEvent.change(box(), { target: { value: '40' } });
    fireEvent.keyDown(box(), { key: 'Enter' });
    expect(onPageChange).toHaveBeenCalledWith(3);
  });

  it('offers Go only for a whole number', () => {
    const onPageChange = vi.fn();
    render(<PageJump pageCount={4} onPageChange={onPageChange} />);
    for (const value of ['-3', '2.5', '1e2']) {
      fireEvent.change(box(), { target: { value } });
      expect(screen.getByRole('button', { name: 'Go' })).toBeDisabled();
      fireEvent.keyDown(box(), { key: 'Enter' });
    }
    expect(onPageChange).not.toHaveBeenCalled();
  });

  it('cannot be used while disabled', () => {
    render(<PageJump pageCount={4} onPageChange={vi.fn()} disabled />);
    expect(box()).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Go' })).toBeDisabled();
  });
});
