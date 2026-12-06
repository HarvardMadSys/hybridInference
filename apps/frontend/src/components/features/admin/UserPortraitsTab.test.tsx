// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('@/lib/api/admin', () => ({
  getUserPortraitSettings: vi.fn(),
  updateUserPortraitSettings: vi.fn(),
  listUserPortraitRuns: vi.fn(),
  getUserPortraitDay: vi.fn(),
  runUserPortraits: vi.fn(),
}));

import {
  getUserPortraitDay,
  getUserPortraitSettings,
  listUserPortraitRuns,
  runUserPortraits,
  updateUserPortraitSettings,
  type UserPortrait,
  type UserPortraitDay,
  type UserPortraitSettings,
} from '@/lib/api/admin';

import { UserPortraitsTab } from './UserPortraitsTab';

const SETTINGS: UserPortraitSettings = {
  enabled: false,
  min_daily_cost: 1,
  max_users: 50,
  model_override: null,
  effective_model: 'glm-5.1',
  api_key_configured: true,
};

function portrait(overrides: Partial<UserPortrait>): UserPortrait {
  return {
    user_id: 'u-1',
    email: 'ada@example.edu',
    user_name: 'Ada',
    day: '2026-12-02',
    status: 'ok',
    stats: { requests: 120, errors: 2, prompt_tokens: 50000, completion_tokens: 3000 },
    portrait: 'A graduate student building a compiler with Claude Code.',
    summary: '- Debugged a parser\n- Wrote tests',
    topics: ['compilers', 'python'],
    labels: ['graduate student', 'agentic coding'],
    risk: 'none',
    concerns: null,
    model: 'glm-5.1',
    sampled_requests: 25,
    error: null,
    generated_at: '2026-12-03T02:45:00Z',
    ...overrides,
  };
}

const DAY: UserPortraitDay = {
  day: '2026-12-02',
  run: {
    day: '2026-12-02',
    started_at: '2026-12-03T02:41:00Z',
    finished_at: '2026-12-03T02:50:00Z',
    users_total: 2,
    users_done: 2,
    users_failed: 0,
    triggered_by: 'schedule',
    error: null,
  },
  portraits: [
    portrait({
      user_id: 'u-2',
      email: 'bot@example.com',
      portrait: 'An automated scraper.',
      topics: ['scraping'],
      risk: 'high',
      concerns: 'Resells access to the gateway.',
    }),
    portrait({}),
  ],
};

beforeEach(() => {
  vi.mocked(getUserPortraitSettings).mockResolvedValue(SETTINGS);
  vi.mocked(listUserPortraitRuns).mockResolvedValue([DAY.run!]);
  vi.mocked(getUserPortraitDay).mockResolvedValue(DAY);
  vi.mocked(runUserPortraits).mockResolvedValue({ day: '2026-12-02', started: true });
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe('UserPortraitsTab', () => {
  it('shows every portrait of the latest day, with its stats and concerns', async () => {
    render(<UserPortraitsTab />);
    expect(await screen.findByText('ada@example.edu')).toBeVisible();
    expect(
      screen.getByText('A graduate student building a compiler with Claude Code.'),
    ).toBeVisible();
    expect(screen.getByText('Resells access to the gateway.')).toBeVisible();
    expect(screen.getByText('risk: high')).toBeVisible();
    expect(screen.getAllByText(/120 requests · 2 errors · 53K tokens/)).toHaveLength(2);
    expect(
      screen.getByText(/Last sweep .*: 2 of 2 accounts over the line portrayed \(by the sweep\)/),
    ).toBeVisible();
    expect(screen.getByRole('link', { name: 'ada@example.edu' })).toHaveAttribute(
      'href',
      '/dashboard/admin/users?q=u-1&open=u-1',
    );
  });

  it('opens the account in Users from each card', async () => {
    render(<UserPortraitsTab />);
    await screen.findByText('ada@example.edu');
    expect(screen.getByRole('link', { name: 'Open account bot@example.com' })).toHaveAttribute(
      'href',
      '/dashboard/admin/users?q=u-2&open=u-2',
    );
  });

  it('sorts by risk first, then by the chosen measure either way', async () => {
    vi.mocked(getUserPortraitDay).mockResolvedValue({
      ...DAY,
      portraits: [
        portrait({
          user_id: 'u-a',
          email: 'a@x.io',
          risk: 'none',
          stats: { requests: 900, cost_usd: 2 },
        }),
        portrait({
          user_id: 'u-b',
          email: 'b@x.io',
          risk: 'high',
          stats: { requests: 10, cost_usd: 1 },
        }),
        portrait({
          user_id: 'u-c',
          email: 'c@x.io',
          risk: 'medium',
          stats: { requests: 300, cost_usd: 5 },
        }),
      ],
    });
    render(<UserPortraitsTab />);
    await screen.findByText('a@x.io');
    const order = () =>
      screen
        .getAllByRole('link', { name: /^Open account / })
        .map((a) => a.getAttribute('aria-label')!.replace('Open account ', ''));

    expect(order()).toEqual(['b@x.io', 'c@x.io', 'a@x.io']);

    const chooseSort = (label: string) => {
      fireEvent.click(screen.getByRole('combobox', { name: 'Sort portraits by' }));
      fireEvent.click(screen.getByRole('option', { name: label }));
    };

    chooseSort('Requests');
    expect(order()).toEqual(['a@x.io', 'c@x.io', 'b@x.io']);

    fireEvent.click(screen.getByRole('button', { name: /^Descending/ }));
    expect(order()).toEqual(['b@x.io', 'c@x.io', 'a@x.io']);

    chooseSort('Account');
    expect(order()).toEqual(['a@x.io', 'b@x.io', 'c@x.io']);
  });

  it('filters to flagged accounts and by text', async () => {
    render(<UserPortraitsTab />);
    await screen.findByText('ada@example.edu');

    fireEvent.click(screen.getByRole('button', { name: 'Flagged (1)' }));
    expect(screen.queryByText('ada@example.edu')).toBeNull();
    expect(screen.getByText('bot@example.com')).toBeVisible();

    fireEvent.click(screen.getByRole('button', { name: 'All (2)' }));
    fireEvent.change(screen.getByLabelText('Search portraits'), { target: { value: 'compilers' } });
    expect(screen.getByText('ada@example.edu')).toBeVisible();
    expect(screen.queryByText('bot@example.com')).toBeNull();
  });

  it('portrays the chosen day on request', async () => {
    render(<UserPortraitsTab />);
    await screen.findByText('ada@example.edu');
    fireEvent.click(screen.getByLabelText('Rewrite existing portraits'));
    fireEvent.click(screen.getByRole('button', { name: 'Portray this day now' }));
    await waitFor(() =>
      expect(runUserPortraits).toHaveBeenCalledWith({ day: '2026-12-02', force: true }),
    );
  });

  it('saves the spend line', async () => {
    vi.mocked(updateUserPortraitSettings).mockResolvedValue({ ...SETTINGS, enabled: true });
    render(<UserPortraitsTab />);
    await screen.findByText('ada@example.edu');
    const save = screen.getByRole('button', { name: 'Save' });
    expect(save).toBeDisabled();

    fireEvent.click(screen.getByLabelText('Portray accounts'));
    fireEvent.change(screen.getByLabelText('Daily spend ($)'), { target: { value: '2.5' } });
    fireEvent.click(save);
    await waitFor(() =>
      expect(updateUserPortraitSettings).toHaveBeenCalledWith({
        enabled: true,
        min_daily_cost: 2.5,
        max_users: 50,
        model_override: '',
      }),
    );
  });

  it('says why no portrait can be written without an analysis key', async () => {
    vi.mocked(getUserPortraitSettings).mockResolvedValue({
      ...SETTINGS,
      api_key_configured: false,
    });
    render(<UserPortraitsTab />);
    expect(await screen.findByText(/No analysis API key is set/)).toBeVisible();
    expect(screen.getByRole('button', { name: 'Portray this day now' })).toBeDisabled();
  });

  it('names the agent that writes the portraits, and why it cannot', async () => {
    vi.mocked(getUserPortraitSettings).mockResolvedValue({
      ...SETTINGS,
      engine: 'agent',
      effective_model: 'agy:gemini-4-hydrogen-high',
      api_key_configured: false,
      engine_problem: 'No agent chosen: pick one in Admin → Settings → Usage Insights.',
    });
    render(<UserPortraitsTab />);
    expect(await screen.findByText('agy:gemini-4-hydrogen-high')).toBeVisible();
    expect(screen.getByText(/on this host, under the account it is signed in with/)).toBeVisible();
    expect(screen.getByPlaceholderText('Not used: an agent writes the portraits')).toBeVisible();
    expect(screen.getByText(/No portrait can be written: No agent chosen/)).toBeVisible();
  });
});

describe('UserPortraitsTab: who sees it', () => {
  it('says that only administrators see portraits', async () => {
    render(<UserPortraitsTab />);
    expect(await screen.findByText(/Only administrators see these\./)).toBeVisible();
  });
});

describe('UserPortraitsTab: labels', () => {
  it("shows each account's labels and finds accounts by them", async () => {
    render(<UserPortraitsTab />);
    await screen.findByText('ada@example.edu');
    // Two portraits, two labels each, every one marked as not a tag.
    expect(screen.getAllByTitle('Label written by the portrait model (not a tag)')).toHaveLength(4);

    fireEvent.change(screen.getByLabelText('Search portraits'), {
      target: { value: 'graduate student' },
    });
    expect(screen.getByText('ada@example.edu')).toBeVisible();
  });
});
