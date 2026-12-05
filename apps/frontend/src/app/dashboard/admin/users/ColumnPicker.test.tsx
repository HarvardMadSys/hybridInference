// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { ColumnPicker } from './ColumnPicker';

vi.mock('@/lib/hooks/useMoney', () => ({ useMoney: () => ({ currency: 'USD' }) }));

afterEach(cleanup);

describe('ColumnPicker', () => {
  it('opens its options inside the console theme and reports a toggle', () => {
    const onChange = vi.fn();
    const { container } = render(
      <div className="console-theme">
        <ColumnPicker hidden={[]} onChange={onChange} />
      </div>,
    );

    fireEvent.click(screen.getByRole('button', { name: 'Columns' }));
    const menu = screen.getByRole('menu', { name: 'Columns' });
    expect(container.querySelector('.console-theme')!.contains(menu)).toBe(true);

    fireEvent.click(within(menu).getAllByRole('checkbox')[0]);
    expect(onChange).toHaveBeenCalledWith([expect.any(String)]);

    fireEvent.keyDown(document, { key: 'Escape' });
    expect(screen.queryByRole('menu')).toBeNull();
  });
});
