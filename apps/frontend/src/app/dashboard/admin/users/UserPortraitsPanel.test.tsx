// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

vi.mock('@/lib/api/admin', () => ({
  getUserPortraitDays: vi.fn(),
  getUserPortraitHistory: vi.fn(),
  getUserPortraitMonth: vi.fn(),
  writeUserPortraitMonth: vi.fn(),
}));

import {
  getUserPortraitDays,
  getUserPortraitHistory,
  getUserPortraitMonth,
  type UserPortrait,
  type UserPortraitDaySummary,
} from '@/lib/api/admin';
import { UserPortraitsPanel } from './UserPortraitsPanel';

const DAYS: UserPortraitDaySummary[] = Array.from({ length: 6 }, (_, i) => ({
  day: `2026-11-${String(30 - i).padStart(2, '0')}`,
  status: i === 4 ? 'no_content' : 'ok',
  risk: i === 1 ? 'high' : 'none',
  topics: [`topic ${i}`],
  requests: 1000 + i,
  cost_usd: 2.5 + i,
}));

function portrait(day: string): UserPortrait {
  return {
    user_id: 'u-1',
    email: null,
    user_name: null,
    day,
    status: 'ok',
    stats: {},
    portrait: `Portrait of ${day}`,
    summary: null,
    topics: [],
    labels: [],
    risk: 'none',
    concerns: null,
    model: null,
    sampled_requests: 0,
    error: null,
    generated_at: null,
  };
}

beforeEach(() => {
  window.localStorage.clear();
  vi.mocked(getUserPortraitMonth).mockResolvedValue({
    period_start: '2026-11-01',
    period_end: '2026-11-30',
    stats: {
      active_days: 9,
      cost_usd: 85.2,
      requests: 23_400,
      portrayed_days: 6,
      risk_days: { none: 4, low: 0, medium: 0, high: 1 },
      topics: [],
      models: [],
    },
    summary: null,
    newer_days: 0,
  });
  vi.mocked(getUserPortraitDays).mockResolvedValue(DAYS);
  vi.mocked(getUserPortraitHistory).mockImplementation(async (_id, limit = 14) =>
    DAYS.slice(0, limit).map((d) => portrait(d.day)),
  );
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

it('lists every day in brief and the latest three in full', async () => {
  render(<UserPortraitsPanel userId="u-1" />);
  const list = await screen.findByRole('list', { name: 'Every day in brief' });
  expect(within(list).getAllByRole('listitem')).toHaveLength(6);
  expect(within(list).getByText('2026-11-29').closest('button')).toHaveTextContent('risk: high');
  expect(within(list).getByText('2026-11-26').closest('button')).toHaveTextContent('no prompts');
  expect(screen.getByText('$3.50')).toBeInTheDocument();
  expect(screen.getByText('6 days')).toBeInTheDocument();
  // The month above the list.
  const month = screen.getByRole('region', { name: 'Past 30 days' });
  expect(await within(month).findByText(/9 active days · \$85\.20/)).toBeInTheDocument();

  expect(await screen.findByText('Portrait of 2026-11-28')).toBeInTheDocument();
  expect(screen.queryByText('Portrait of 2026-11-27')).not.toBeInTheDocument();
  expect(getUserPortraitHistory).toHaveBeenLastCalledWith('u-1', 3);
});

it('shows as many latest days in full as the administrator asks, and remembers it', async () => {
  render(<UserPortraitsPanel userId="u-1" />);
  const input = await screen.findByRole('spinbutton', { name: 'Days shown in full' });
  fireEvent.change(input, { target: { value: '5' } });
  expect(await screen.findByText('Portrait of 2026-11-26')).toBeInTheDocument();
  expect(getUserPortraitHistory).toHaveBeenLastCalledWith('u-1', 5);
  expect(window.localStorage.getItem('admin.userPortraits.fullDays')).toBe('5');

  fireEvent.change(input, { target: { value: '0' } });
  await waitFor(() => expect(screen.queryByText(/^Portrait of/)).not.toBeInTheDocument());

  fireEvent.change(input, { target: { value: '500' } });
  expect(input).toHaveValue(90);
});

it('starts from the number kept in this browser', async () => {
  window.localStorage.setItem('admin.userPortraits.fullDays', '1');
  render(<UserPortraitsPanel userId="u-1" />);
  expect(await screen.findByText('Portrait of 2026-11-30')).toBeInTheDocument();
  await waitFor(() => expect(getUserPortraitHistory).toHaveBeenLastCalledWith('u-1', 1));
  expect(screen.queryByText('Portrait of 2026-11-29')).not.toBeInTheDocument();
});

it('opens an older day in full when it is picked from the list', async () => {
  render(<UserPortraitsPanel userId="u-1" />);
  const list = await screen.findByRole('list', { name: 'Every day in brief' });
  fireEvent.click(within(list).getByText('2026-11-25'));
  expect(await screen.findByText('Portrait of 2026-11-25')).toBeInTheDocument();
  expect(screen.getByRole('spinbutton', { name: 'Days shown in full' })).toHaveValue(6);
});
