// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { cleanup, render, screen, within } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';
import type { ActiveHours } from '@/lib/api/user';
import { ActiveHoursHeatmap, LEVEL_FILLS, busiest, level } from './ActiveHoursHeatmap';

afterEach(cleanup);

const DATA: ActiveHours = {
  days: 30,
  timezone: 'America/New_York',
  start: '2026-11-13T05:00:00Z',
  end: '2026-12-12T12:00:00Z',
  window_hours: 703,
  requests: 112,
  active_hours: 7,
  active_days: 4,
  cells: [
    { weekday: 0, hour: 9, requests: 100, active_hours: 4 },
    { weekday: 0, hour: 10, requests: 4, active_hours: 1 },
    { weekday: 4, hour: 22, requests: 8, active_hours: 2 },
  ],
};

describe('level', () => {
  it('is 0 for none and 1 to 5 otherwise, on a square-root scale', () => {
    expect(level(0, 100)).toBe(0);
    expect(level(5, 0)).toBe(0);
    expect(level(1, 100)).toBe(1);
    expect(level(4, 100)).toBe(1);
    expect(level(25, 100)).toBe(3);
    expect(level(100, 100)).toBe(LEVEL_FILLS.length - 1);
  });
});

describe('busiest', () => {
  it('is the hour with the most requests, the earliest of a tie', () => {
    expect(busiest(DATA.cells!)).toEqual(DATA.cells![0]);
    expect(
      busiest([
        { weekday: 1, hour: 3, requests: 2, active_hours: 1 },
        { weekday: 2, hour: 3, requests: 2, active_hours: 1 },
      ]),
    ).toMatchObject({ weekday: 1 });
    expect(busiest([])).toBeNull();
  });
});

describe('ActiveHoursHeatmap', () => {
  it('shows the figures, the busiest hour and the zone they are in', () => {
    render(<ActiveHoursHeatmap data={DATA} />);

    expect(screen.getByText('Active hours').nextSibling).toHaveTextContent('7');
    // The hours the window touched, from the backend: not 30 × 24.
    expect(screen.getByText('of 703 hours')).toBeInTheDocument();
    expect(screen.getByText('of 30 days')).toBeInTheDocument();
    expect(screen.getByText('Mon 09:00')).toBeInTheDocument();
    expect(screen.getByText('100 requests')).toBeInTheDocument();
    expect(screen.getByText('Times in America/New_York.')).toBeInTheDocument();
  });

  it('draws a cell for every hour of the week, each named in words', () => {
    render(<ActiveHoursHeatmap data={DATA} />);
    const table = screen.getByRole('table', { name: 'Requests by weekday and hour of the day' });

    const rows = within(table).getAllByRole('row');
    expect(rows).toHaveLength(8);
    expect(within(table).getAllByRole('cell')).toHaveLength(7 * 24);
    const busy = within(table).getByTitle('Monday 09:00–10:00: 100 requests, in 4 active hours');
    expect(busy.querySelector('[data-level]')).toHaveAttribute('data-level', '5');
    const quiet = within(table).getByTitle('Sunday 23:00–00:00: no requests');
    expect(quiet.querySelector('[data-level]')).toHaveAttribute('data-level', '0');
    expect(
      within(table).getByTitle('Friday 22:00–23:00: 8 requests, in 2 active hours'),
    ).toBeInTheDocument();
  });

  it('says when there were no requests', () => {
    render(
      <ActiveHoursHeatmap
        data={{ ...DATA, requests: 0, active_hours: 0, active_days: 0, cells: [] }}
      />,
    );

    expect(screen.getByText('No requests in this period.')).toBeInTheDocument();
    expect(screen.queryByRole('table')).not.toBeInTheDocument();
  });

  it('says when the figures could not be read', () => {
    render(
      <ActiveHoursHeatmap
        data={{ ...DATA, requests: null, active_hours: null, active_days: null, cells: null }}
      />,
    );

    expect(screen.getByText(/could not be read just now/)).toBeInTheDocument();
    expect(screen.queryByRole('table')).not.toBeInTheDocument();
  });
});
