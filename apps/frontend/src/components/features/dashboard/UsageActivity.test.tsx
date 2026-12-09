// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { SiteConfigProvider } from '@/components/providers/SiteConfigProvider';
import { buildTimeSiteConfig } from '@/config/site-config';
import type {
  UsageActivity as Activity,
  UsageActivityBreakdown,
  UsageActivityKey,
} from '@/lib/api/user';

// The chart is loaded with next/dynamic; jsdom cannot lay out recharts anyway.
// `data-values` is each value as the chart writes it in its tooltip.
vi.mock('next/dynamic', () => ({
  default:
    () =>
    (props: {
      kind: string;
      name: string;
      points: Array<{ label: string; value: number }>;
      formatValue: (value: number) => string;
    }) => (
      <div
        data-testid="chart"
        data-kind={props.kind}
        data-name={props.name}
        data-values={props.points.map((point) => props.formatValue(point.value)).join(' ')}
      >
        {props.points.map((point) => `${point.label}=${point.value}`).join(' ')}
      </div>
    ),
}));

const state = vi.hoisted(() => ({ activity: vi.fn() }));
vi.mock('@/lib/hooks', () => ({
  useUsageActivity: (period: string) => state.activity(period),
}));

import { UsageActivity } from './UsageActivity';

function day(date: string, requests: number, cost: number, tokens = [0, 0]) {
  return {
    bucket: `${date}T00:00:00Z`,
    requests,
    prompt_tokens: tokens[0],
    completion_tokens: tokens[1],
    cost_usd: cost,
  };
}

const BREAKDOWN: UsageActivityBreakdown = {
  requests: 1000,
  ok: 999,
  failed: 1,
  queued: 0,
  window: 50_000,
  capped: false,
  avg_latency_ms: 1534.5,
  avg_ttft_ms: 400,
  p50_latency_ms: 1234.5,
  p95_latency_ms: 3400,
  p50_ttft_ms: 321,
  p95_ttft_ms: 900,
  models: [
    {
      model_id: 'glm-4.6',
      requests: 600,
      ok: 597,
      failed: 1,
      queued: 2,
      prompt_tokens: 120_000,
      completion_tokens: 30_000,
      cached_tokens: 0,
      avg_latency_ms: 950,
      avg_ttft_ms: 300,
      p50_latency_ms: 850,
      output_tokens_per_sec: 41.25,
      cost_usd: 1.25,
    },
    {
      model_id: 'deepseek-v3.2',
      requests: 400,
      ok: 400,
      failed: 0,
      queued: 0,
      prompt_tokens: 80_000,
      completion_tokens: 20_000,
      cached_tokens: 0,
      avg_latency_ms: null,
      avg_ttft_ms: null,
      p50_latency_ms: null,
      output_tokens_per_sec: null,
      cost_usd: 0.004,
    },
  ],
  failures: [{ status_code: 429, requests: 1 }],
};

function usage(requests: number, failed: number, cost: number) {
  return {
    requests,
    ok: requests - failed,
    failed,
    queued: 0,
    prompt_tokens: requests * 100,
    completion_tokens: requests * 10,
    cached_tokens: 0,
    cost_usd: cost,
  };
}

const KEYS: UsageActivityKey[] = [
  { source: 'key', key_prefix: 'sk-laptop', name: 'laptop', active: true, ...usage(700, 1, 1) },
  { source: 'key', key_prefix: 'sk-old', name: null, active: false, ...usage(200, 0, 0.2) },
  { source: 'no_key', ...usage(60, 0, 0.04) },
  { source: 'other', ...usage(40, 0, 0.014) },
];

const WEEK: Activity = {
  period: '7d',
  days: [
    day('2026-12-03', 0, 0),
    day('2026-12-04', 0, 0),
    day('2026-12-05', 300, 0.5, [60_000, 15_000]),
    day('2026-12-06', 0, 0),
    day('2026-12-07', 200, 0.25, [40_000, 10_000]),
    day('2026-12-08', 0, 0),
    day('2026-12-09', 500, 0.504, [100_000, 25_000]),
  ],
  // Against the week's 1,000 requests, 250,000 tokens and $1.254: up 25%,
  // unchanged, down 50%.
  previous: {
    requests: 800,
    prompt_tokens: 200_000,
    completion_tokens: 50_000,
    cost_usd: 2.508,
  },
  breakdown: BREAKDOWN,
};

function loaded(data: Activity | undefined, extra: Record<string, unknown> = {}) {
  state.activity.mockReturnValue({ data, isLoading: false, error: null, ...extra });
}

function renderCard(config = buildTimeSiteConfig) {
  return render(
    <SiteConfigProvider initialConfig={config}>
      <UsageActivity />
    </SiteConfigProvider>,
  );
}

beforeEach(() => {
  state.activity.mockReset();
});

afterEach(() => cleanup());

describe('UsageActivity days', () => {
  it('charts the requests of each UTC day, quiet days included, and totals each figure', () => {
    loaded(WEEK);
    renderCard();

    expect(state.activity).toHaveBeenCalledWith('7d');
    const chart = screen.getByTestId('chart');
    expect(chart).toHaveAttribute('data-kind', 'bar');
    expect(chart).toHaveTextContent(
      'Dec 3=0 Dec 4=0 Dec 5=300 Dec 6=0 Dec 7=200 Dec 8=0 Dec 9=500',
    );
    const figures = screen.getByRole('group', { name: 'Figure shown' });
    expect(within(figures).getByRole('button', { name: /Requests\s*1,000/ })).toHaveAttribute(
      'aria-pressed',
      'true',
    );
    expect(within(figures).getByRole('button', { name: /Tokens\s*250,000/ })).toBeInTheDocument();
    expect(
      within(figures).getByRole('button', { name: /Estimated cost\s*\$1\.254/ }),
    ).toBeInTheDocument();
  });

  it('says how each total moved from the days before, in words for a screen reader', () => {
    loaded(WEEK);
    renderCard();

    expect(screen.getByText(/Changes compare with the 7 days before\./)).toBeInTheDocument();
    const figures = screen.getByRole('group', { name: 'Figure shown' });
    expect(
      within(figures).getByRole('button', {
        name: /Requests\s*1,000\s*Up 25% on the 7 days before/,
      }),
    ).toHaveTextContent('▲ 25%');
    expect(
      within(figures).getByRole('button', {
        name: /Tokens\s*250,000\s*The same as the 7 days before/,
      }),
    ).toHaveTextContent('Unchanged');
    expect(
      within(figures).getByRole('button', {
        name: /Estimated cost\s*\$1\.254\s*Down 50% on the 7 days before/,
      }),
    ).toHaveTextContent('▼ 50%');
  });

  it('rounds a move down, calls a start from nothing new, and says nothing of two zeros', () => {
    loaded({
      ...WEEK,
      period: '30d',
      // 1,000 against 1,001 is down less than 1%; 250,000 tokens from none is
      // new; no spend either time is no change to tell.
      days: WEEK.days.map((d) => ({ ...d, cost_usd: 0 })),
      previous: { requests: 1001, prompt_tokens: 0, completion_tokens: 0, cost_usd: 0 },
    });
    renderCard();
    fireEvent.click(screen.getByRole('combobox', { name: 'Activity period' }));
    fireEvent.click(screen.getByRole('option', { name: 'Last 30 days' }));

    const figures = screen.getByRole('group', { name: 'Figure shown' });
    expect(within(figures).getByRole('button', { name: /^Requests/ })).toHaveTextContent('▼ <1%');
    expect(
      within(figures).getByRole('button', { name: /None in the 30 days before/ }),
    ).toHaveTextContent('New');
    expect(within(figures).getByRole('button', { name: /^Estimated cost/ })).toHaveAccessibleName(
      /^Estimated cost\s*\$0\.00$/,
    );
  });

  it.each([
    ['not sent', undefined],
    ['not read in time', null],
  ])('shows no change without the days before to compare with (%s)', (_, previous) => {
    loaded({ ...WEEK, previous });
    renderCard();

    expect(screen.queryByText(/Changes compare/)).not.toBeInTheDocument();
    expect(screen.queryByText(/[▲▼]/)).not.toBeInTheDocument();
  });

  it('charts the tokens or the spend when they are chosen', () => {
    loaded(WEEK);
    renderCard();

    fireEvent.click(screen.getByRole('button', { name: /Tokens/ }));
    expect(screen.getByTestId('chart')).toHaveTextContent('Dec 5=75000');

    fireEvent.click(screen.getByRole('button', { name: /Estimated cost/ }));
    const chart = screen.getByTestId('chart');
    expect(chart).toHaveAttribute('data-name', 'Estimated cost');
    expect(chart.getAttribute('data-values')).toContain('$0.504');
  });

  it('shows every figure of every day as a table, newest first', () => {
    loaded(WEEK);
    renderCard();

    fireEvent.click(screen.getByRole('button', { name: 'Table' }));

    expect(screen.queryByTestId('chart')).not.toBeInTheDocument();
    const table = screen.getByRole('table', { name: 'Activity by day' });
    const rows = within(table).getAllByRole('row');
    expect(rows).toHaveLength(8);
    expect(
      within(rows[0])
        .getAllByRole('columnheader')
        .map((cell) => cell.textContent),
    ).toEqual(['Day (UTC)', 'Requests', 'Input tokens', 'Output tokens', 'Estimated cost']);
    expect(
      within(rows[1])
        .getAllByRole('cell')
        .map((cell) => cell.textContent),
    ).toEqual(['Dec 9', '500', '100,000', '25,000', '$0.504']);
    expect(within(rows[7]).getAllByRole('cell')[0]).toHaveTextContent('Dec 3');
    // A figure chosen from the table goes back to the chart.
    fireEvent.click(screen.getByRole('button', { name: /Requests/ }));
    expect(screen.getByTestId('chart')).toBeInTheDocument();
  });

  it('asks for the 30 days when they are chosen', () => {
    loaded(WEEK);
    renderCard();

    fireEvent.click(screen.getByRole('combobox', { name: 'Activity period' }));
    fireEvent.click(screen.getByRole('option', { name: 'Last 30 days' }));

    expect(state.activity).toHaveBeenLastCalledWith('30d');
  });

  it('says a period without requests is quiet, with no chart or breakdown', () => {
    loaded({
      period: '7d',
      days: WEEK.days.map((d) => ({ ...d, requests: 0, cost_usd: 0 })),
      previous: WEEK.previous,
      breakdown: { ...BREAKDOWN, requests: 0, ok: 0, failed: 0, models: [] },
    });
    renderCard();

    expect(
      screen.getByText('No requests in this period. The 7 days before had 800.'),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Changes compare/)).not.toBeInTheDocument();
    expect(screen.queryByTestId('chart')).not.toBeInTheDocument();
    expect(screen.queryByText('How your requests ended')).not.toBeInTheDocument();
  });

  it('shows a failed load, and a spinner while it loads', () => {
    loaded(undefined, { error: new Error('503') });
    renderCard();
    expect(
      screen.getByText('Failed to load your activity. Please try again later.'),
    ).toBeInTheDocument();
    cleanup();

    loaded(undefined, { isLoading: true });
    const { container } = renderCard();
    expect(container.querySelector('.animate-spin')).not.toBeNull();
  });

  it('keeps showing what it has when a refresh fails', () => {
    loaded(WEEK, { error: new Error('503') });
    renderCard();

    expect(screen.queryByText(/Failed to load your activity/)).not.toBeInTheDocument();
    expect(screen.getByTestId('chart')).toBeInTheDocument();
  });

  it('writes the spend in the currency the days came in', () => {
    loaded({
      ...WEEK,
      days: WEEK.days.map((d) => ({ ...d, currency: 'CNY' as const, cost: d.cost_usd * 7 })),
      breakdown: null,
    });
    renderCard({ ...buildTimeSiteConfig, accounting: { currency: 'CNY' as const } });

    expect(screen.getByRole('button', { name: /Estimated cost\s*¥8\.778/ })).toBeInTheDocument();
  });
});

describe('UsageActivity breakdown', () => {
  it('says how the requests ended and how fast they were', () => {
    loaded(WEEK);
    renderCard();

    expect(screen.getByText('How your requests ended')).toBeInTheDocument();
    // 999 of 1,000 is 99.9%, never rounded up to 100%.
    expect(screen.getByText('99.9%')).toBeInTheDocument();
    expect(screen.getByText('999 of 1,000 requests')).toBeInTheDocument();
    // Medians, with the 95th percentiles under them.
    expect(screen.getByText('Median latency', { selector: 'div' })).toBeInTheDocument();
    expect(screen.getByText('1.2s')).toBeInTheDocument();
    expect(screen.getByText('95% of succeeded requests within 3.4s')).toBeInTheDocument();
    expect(screen.getByText('321ms')).toBeInTheDocument();
    expect(screen.getByText('95% of streamed requests within 900ms')).toBeInTheDocument();
    expect(screen.queryByText(/Model queued:/)).not.toBeInTheDocument();
    expect(screen.queryByText(/newest/)).not.toBeInTheDocument();
  });

  it('counts the model-queued requests beside the failed ones', () => {
    loaded({ ...WEEK, breakdown: { ...BREAKDOWN, ok: 990, failed: 4, queued: 6 } });
    renderCard();

    expect(screen.getByText('Model queued: 6')).toBeInTheDocument();
    expect(screen.getByText('99%')).toBeInTheDocument();
  });

  it('lists the models, the highest cost first, with their failures and speed', () => {
    loaded(WEEK);
    renderCard();

    const table = screen.getByRole('table', { name: 'Requests by model' });
    const rows = within(table).getAllByRole('row');
    expect(
      within(rows[0])
        .getAllByRole('columnheader')
        .map((cell) => cell.textContent),
    ).toEqual([
      'Model',
      'Requests',
      'Failed',
      'Median latency',
      'Output speed',
      'Input tokens',
      'Output tokens',
      'Estimated cost',
    ]);
    expect(
      within(rows[1])
        .getAllByRole('cell')
        .map((cell) => cell.textContent),
    ).toEqual([
      'glm-4.6',
      '600',
      '1 · 2 queued',
      '850ms',
      '41.3 tok/s',
      '120,000',
      '30,000',
      '$1.25',
    ]);
    expect(
      within(rows[2])
        .getAllByRole('cell')
        .map((cell) => cell.textContent),
    ).toEqual(['deepseek-v3.2', '400', '0', '—', '—', '80,000', '20,000', '$0.0040']);
    expect(screen.getByText(/Output speed is the median of streamed answers/)).toBeInTheDocument();
  });

  it('says why the failed requests failed, from their statuses, the commonest first', () => {
    loaded({
      ...WEEK,
      breakdown: {
        ...BREAKDOWN,
        ok: 990,
        failed: 10,
        failures: [
          { status_code: 429, requests: 6 },
          { status_code: 400, requests: 3 },
          { status_code: 502, requests: 1 },
        ],
      },
    });
    renderCard();

    expect(screen.getByText('Why requests failed')).toBeInTheDocument();
    const items = within(screen.getByRole('list')).getAllByRole('listitem');
    expect(items.map((item) => item.textContent)).toEqual([
      '429Limit reachedA rate, concurrency or spending limit was reached.660%',
      '400Invalid requestA parameter was missing or not one the model accepts.330%',
      "502Server errorThe gateway or the model's provider failed to answer.110%",
    ]);
  });

  it('lists no failures when none failed', () => {
    loaded({ ...WEEK, breakdown: { ...BREAKDOWN, failed: 0, ok: 1000, failures: [] } });
    renderCard();

    expect(screen.queryByText('Why requests failed')).not.toBeInTheDocument();
  });

  it('lists the API keys by name and prefix, the keyless and deleted ones apart', () => {
    loaded({ ...WEEK, breakdown: { ...BREAKDOWN, keys: KEYS } });
    renderCard();

    const table = screen.getByRole('table', { name: 'Requests by API key' });
    const rows = within(table).getAllByRole('row');
    expect(
      within(rows[0])
        .getAllByRole('columnheader')
        .map((cell) => cell.textContent),
    ).toEqual(['API key', 'Requests', 'Failed', 'Input tokens', 'Output tokens', 'Estimated cost']);
    expect(rows.slice(1).map((row) => within(row).getAllByRole('cell')[0].textContent)).toEqual([
      'laptopsk-laptop…',
      'Unnamed keysk-old…revoked',
      'Without an API key',
      'Deleted or other keys',
    ]);
    expect(
      within(rows[1])
        .getAllByRole('cell')
        .slice(1)
        .map((cell) => cell.textContent),
    ).toEqual(['700', '1', '70,000', '7,000', '$1.00']);
  });

  it('leaves out the keys table when one key made every request', () => {
    loaded({ ...WEEK, breakdown: { ...BREAKDOWN, keys: KEYS.slice(0, 1) } });
    renderCard();

    expect(screen.queryByRole('table', { name: 'Requests by API key' })).not.toBeInTheDocument();
  });

  it('says when it covers only the newest requests of the period', () => {
    loaded({ ...WEEK, breakdown: { ...BREAKDOWN, capped: true } });
    renderCard();

    expect(
      screen.getByText('Counts your newest 50,000 requests of this period, which had more.'),
    ).toBeInTheDocument();
  });

  it('still shows the days when the breakdown could not be read', () => {
    loaded({ ...WEEK, breakdown: null });
    renderCard();

    expect(screen.getByTestId('chart')).toBeInTheDocument();
    expect(screen.getByText(/could not be read just now/)).toBeInTheDocument();
    expect(screen.queryByText('How your requests ended')).not.toBeInTheDocument();
  });

  it('links nowhere: Home leaves other pages to the navigation', () => {
    loaded({ ...WEEK, breakdown: { ...BREAKDOWN, keys: KEYS } });
    renderCard();

    expect(screen.queryAllByRole('link')).toHaveLength(0);
  });
});
