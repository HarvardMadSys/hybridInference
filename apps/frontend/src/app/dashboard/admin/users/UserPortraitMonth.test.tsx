// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';

vi.mock('@/lib/api/admin', () => ({
  getUserPortraitMonth: vi.fn(),
  writeUserPortraitMonth: vi.fn(),
}));

import {
  getUserPortraitMonth,
  writeUserPortraitMonth,
  type UserPortraitMonth as Month,
  type UserPortraitMonthSummary,
} from '@/lib/api/admin';
import { UserPortraitMonth } from './UserPortraitMonth';

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

const MONTH: Month = {
  period_start: '2026-11-04',
  period_end: '2026-12-03',
  stats: {
    active_days: 18,
    cost_usd: 85.2,
    requests: 23_400,
    portrayed_days: 12,
    risk_days: { none: 8, low: 1, medium: 2, high: 1 },
    topics: [
      { topic: 'rust', days: 8 },
      { topic: 'ci', days: 5 },
    ],
    models: [{ model: 'glm-5.1', requests: 12_000 }],
  },
  summary: null,
  newer_days: 0,
};

const SUMMARY: UserPortraitMonthSummary = {
  period_start: '2026-11-04',
  period_end: '2026-12-03',
  days: 12,
  overview: 'A student building a Rust CLI, busier since 2026-11-20.',
  summary: '- Parser work from 2026-11-20\n- CI fixes on 2026-12-01',
  risk: 'medium',
  concerns: 'Shares one key across several machines.',
  model: 'glm-5.1',
  generated_by: 'admin-1',
  generated_at: '2026-12-03T14:05:00Z',
};

function panel() {
  render(<UserPortraitMonth userId="u-1" />);
  return screen.getByRole('region', { name: 'Past 30 days' });
}

it("shows the month's numbers, and offers a summary when there is none", async () => {
  vi.mocked(getUserPortraitMonth).mockResolvedValue(MONTH);
  const month = panel();
  expect(
    await within(month).findByText('18 active days · $85.20 · 23,400 requests · 12 portrayed days'),
  ).toBeInTheDocument();
  expect(within(month).getByText('2026-11-04 – 2026-12-03')).toBeInTheDocument();
  expect(
    within(month).getByText('Risk on portrayed days: 1 high · 2 medium · 1 low'),
  ).toBeInTheDocument();
  expect(within(month).getByText('Topics: rust (8 days) · ci (5)')).toBeInTheDocument();
  expect(within(month).getByText('Models: glm-5.1 (12K)')).toBeInTheDocument();
  expect(within(month).getByText(/No summary yet/)).toBeInTheDocument();
  expect(within(month).getByRole('button', { name: 'Summarize' })).toBeEnabled();
  expect(getUserPortraitMonth).toHaveBeenCalledWith('u-1');
});

it('writes the summary on request and shows it', async () => {
  vi.mocked(getUserPortraitMonth).mockResolvedValue(MONTH);
  let answer: (m: Month) => void = () => {};
  vi.mocked(writeUserPortraitMonth).mockReturnValue(
    new Promise<Month>((resolve) => {
      answer = resolve;
    }),
  );
  const month = panel();
  fireEvent.click(await within(month).findByRole('button', { name: 'Summarize' }));
  expect(within(month).getByRole('button', { name: 'Summarizing…' })).toBeDisabled();
  expect(writeUserPortraitMonth).toHaveBeenCalledWith('u-1');

  answer({ ...MONTH, summary: SUMMARY });
  expect(await within(month).findByText(SUMMARY.overview)).toBeInTheDocument();
  expect(within(month).getByText('Parser work from 2026-11-20')).toBeInTheDocument();
  expect(within(month).getByText(SUMMARY.concerns!)).toBeInTheDocument();
  expect(within(month).getByText('risk: medium')).toBeInTheDocument();
  expect(within(month).getByText(/by glm-5\.1 from 12 daily portraits$/)).toBeInTheDocument();
  expect(within(month).getByRole('button', { name: 'Rewrite summary' })).toBeEnabled();
  expect(within(month).queryByText(/No summary yet/)).not.toBeInTheDocument();
});

it('says when newer portraits arrived and which days an older summary covers', async () => {
  vi.mocked(getUserPortraitMonth).mockResolvedValue({
    ...MONTH,
    summary: { ...SUMMARY, period_start: '2026-11-01', period_end: '2026-11-30' },
    newer_days: 2,
  });
  const month = panel();
  expect(
    await within(month).findByText('2 newer portraits since: rewrite to include them'),
  ).toBeInTheDocument();
  expect(
    within(month).getByText(/from 12 daily portraits \(2026-11-01 – 2026-11-30\)$/),
  ).toBeInTheDocument();
});

it('cannot summarize a month without a portrait with content', async () => {
  vi.mocked(getUserPortraitMonth).mockResolvedValue({
    ...MONTH,
    stats: { ...MONTH.stats, portrayed_days: 2, risk_days: {}, topics: [], models: [] },
  });
  const month = panel();
  expect(
    await within(month).findByText('No portrait with content in these 30 days to summarize.'),
  ).toBeInTheDocument();
  expect(within(month).getByRole('button', { name: 'Summarize' })).toBeDisabled();
  expect(within(month).queryByText(/^Risk on portrayed days/)).not.toBeInTheDocument();
});

it('shows why a summary could not be written and keeps the earlier one', async () => {
  vi.mocked(getUserPortraitMonth).mockResolvedValue({ ...MONTH, summary: SUMMARY });
  vi.mocked(writeUserPortraitMonth).mockRejectedValue(
    new Error('The summary could not be written: no overview.'),
  );
  const month = panel();
  fireEvent.click(await within(month).findByRole('button', { name: 'Rewrite summary' }));
  expect(
    await within(month).findByText('The summary could not be written: no overview.'),
  ).toBeInTheDocument();
  expect(within(month).getByText(SUMMARY.overview)).toBeInTheDocument();
  expect(within(month).getByRole('button', { name: 'Rewrite summary' })).toBeEnabled();
});
