// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';

const state = vi.hoisted(() => ({ hours: vi.fn() }));
vi.mock('@/lib/hooks', () => ({
  useActiveHours: (period: string) => state.hours(period),
}));

import { ActiveHours } from './ActiveHours';

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

const DATA = {
  days: 30,
  timezone: 'Asia/Shanghai',
  start: '2026-11-12T16:00:00Z',
  end: '2026-12-12T12:00:00Z',
  window_hours: 716,
  requests: 5,
  active_hours: 3,
  active_days: 2,
  cells: [{ weekday: 3, hour: 20, requests: 5, active_hours: 3 }],
};

it("shows the last 30 days of the account's hours by default", () => {
  state.hours.mockReturnValue({ data: DATA, isLoading: false, error: null });

  render(<ActiveHours />);

  expect(screen.getByRole('heading', { name: 'Active hours' })).toBeInTheDocument();
  expect(state.hours).toHaveBeenCalledWith('30d');
  expect(screen.getByText('Times in Asia/Shanghai.')).toBeInTheDocument();
  expect(screen.getByText('Thu 20:00')).toBeInTheDocument();
});

it('says when nothing could be loaded', () => {
  state.hours.mockReturnValue({ data: undefined, isLoading: false, error: new Error('x') });

  render(<ActiveHours />);

  expect(screen.getByText(/Failed to load your active hours/)).toBeInTheDocument();
});
