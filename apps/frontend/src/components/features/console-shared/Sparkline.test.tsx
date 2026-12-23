// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';

import { Sparkline } from './Sparkline';

afterEach(cleanup);

function path(values: Array<number | null>): string | null {
  render(<Sparkline values={values} label="7-day cost trend" />);
  return screen.getByRole('img').querySelector('path')!.getAttribute('d');
}

describe('Sparkline', () => {
  it('is one labelled image of the given size and colour', () => {
    render(<Sparkline values={[1, 2]} label="7-day cost trend" color="#123456" />);

    const image = screen.getByRole('img', { name: '7-day cost trend' });
    expect(image).toHaveAttribute('width', '60');
    expect(image).toHaveAttribute('height', '16');
    expect(image.querySelector('path')).toHaveAttribute('stroke', '#123456');
  });

  it('scales from zero to the highest value', () => {
    // Not from the lowest: a steady 2 beside a 4 sits halfway, not on the floor.
    expect(path([2, 4, 0])).toBe('M5.00,8.00h0L30.00,5.00L55.00,11.00');
  });

  it('leaves a gap at a null, and a dot for a day alone', () => {
    expect(path([4, null, 4, 0])).toBe('M5.00,5.00h0M38.33,5.00h0L55.00,11.00');
  });

  it('draws a flat line in the middle when every day is zero', () => {
    expect(path([0, 0])).toBe('M5.00,8.00h0L55.00,8.00');
  });

  it('shows a dash without any value', () => {
    render(<Sparkline values={[]} label="7-day cost trend" />);
    expect(screen.getByText('—')).toBeInTheDocument();
    expect(screen.queryByRole('img')).toBeNull();
  });
});
