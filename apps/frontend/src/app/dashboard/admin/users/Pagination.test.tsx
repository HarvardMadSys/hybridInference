// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { chooseOption } from '@/test-utils/select';

import { Pagination } from './Pagination';

afterEach(cleanup);

describe('Pagination', () => {
  it('advances the page when Next is clicked', () => {
    const onPageChange = vi.fn();
    render(
      <Pagination
        page={0}
        pageSize={50}
        total={120}
        count={50}
        onPageChange={onPageChange}
        onPageSizeChange={vi.fn()}
      />,
    );
    fireEvent.click(screen.getByRole('button', { name: 'Next' }));
    expect(onPageChange).toHaveBeenCalledWith(1);
  });

  it('reports a new page size selection', () => {
    const onPageSizeChange = vi.fn();
    render(
      <Pagination
        page={0}
        pageSize={50}
        total={120}
        count={50}
        onPageChange={vi.fn()}
        onPageSizeChange={onPageSizeChange}
      />,
    );
    const trigger = screen.getByRole('combobox', { name: 'Rows per page' });
    expect(trigger).toHaveTextContent('50');
    chooseOption('Rows per page', '250');
    expect(onPageSizeChange).toHaveBeenCalledTimes(1);
    expect(onPageSizeChange).toHaveBeenCalledWith(250);
  });

  it('does not render a reversed range when the page is out of range (count=0, total>0)', () => {
    // Transient state after a mutation shrinks total below the current offset,
    // before the parent clamps `page`. Must not show "Showing 201–200".
    render(
      <Pagination
        page={2}
        pageSize={100}
        total={200}
        count={0}
        onPageChange={vi.fn()}
        onPageSizeChange={vi.fn()}
      />,
    );
    expect(screen.getByText(/Showing/)).toHaveTextContent('Showing 0–0 of 200');
  });
});
