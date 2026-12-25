import '@testing-library/jest-dom/vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';

vi.mock('@/lib/api/admin', () => ({ getUserActiveHours: vi.fn() }));

import { getUserActiveHours } from '@/lib/api/admin';
import { UserActiveHours } from './UserActiveHours';

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

function answer(days: number) {
  return {
    days,
    timezone: 'Europe/Paris',
    start: '2026-11-12T12:00:00Z',
    end: '2026-12-12T12:00:00Z',
    window_hours: (days - 1) * 24 + 13,
    requests: 3,
    active_hours: 2,
    active_days: 1,
    cells: [{ weekday: 2, hour: 14, requests: 3, active_hours: 2 }],
  };
}

it("reads the user's last 30 days when it opens, and another window on a click", async () => {
  vi.mocked(getUserActiveHours).mockImplementation(async (_user, days = 30) => answer(days));

  render(<UserActiveHours userId="u-42" />);

  expect(await screen.findByText('Times in Europe/Paris.')).toBeInTheDocument();
  expect(screen.getByText('of 709 hours')).toBeInTheDocument();
  expect(getUserActiveHours).toHaveBeenCalledWith('u-42', 30);
  const windowControls = screen.getByText('30d').closest('div')!;
  expect(within(windowControls).getByRole('button', { name: '30d' })).toHaveAttribute(
    'aria-pressed',
    'true',
  );

  fireEvent.click(within(windowControls).getByRole('button', { name: '7d' }));

  expect(await screen.findByText('of 157 hours')).toBeInTheDocument();
  expect(getUserActiveHours).toHaveBeenLastCalledWith('u-42', 7);
});

it("drops the last window's heatmap when another window cannot be read", async () => {
  vi.mocked(getUserActiveHours).mockImplementation(async (_user, days = 30) => {
    if (days === 7) throw new Error('timed out');
    return answer(days);
  });

  render(<UserActiveHours userId="u-42" />);
  expect(await screen.findByText('of 709 hours')).toBeInTheDocument();

  const windowControls = screen.getByText('7d').closest('div')!;
  fireEvent.click(within(windowControls).getByRole('button', { name: '7d' }));

  expect(await screen.findByText('Failed to load: timed out')).toBeInTheDocument();
  expect(screen.queryByText('of 709 hours')).not.toBeInTheDocument();
  expect(screen.queryByRole('table')).not.toBeInTheDocument();
});

it('says when the read failed', async () => {
  vi.mocked(getUserActiveHours).mockRejectedValue(new Error('boom'));

  render(<UserActiveHours userId="u-42" />);

  await waitFor(() => expect(screen.getByText('Failed to load: boom')).toBeInTheDocument());
});
