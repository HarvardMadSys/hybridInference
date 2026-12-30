import '@testing-library/jest-dom/vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import type { ComponentType, ReactElement, ReactNode } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { RoutewiseDecisionsPanel, fillBucketGaps } from './RoutewiseDecisionsPanel';

// Render recharts primitives as simple elements so DOM assertions stay robust to
// SVG internals: <Bar> surfaces its `name` as text (legend labels).
vi.mock('recharts', () => ({
  Bar: ({ name, fill }: { name?: string; fill?: string }) =>
    name ? (
      <span data-fill={fill} data-testid={`bar-${name}`}>
        {name}
      </span>
    ) : null,
  BarChart: ({ children }: { children?: ReactNode }) => <div>{children}</div>,
  CartesianGrid: () => null,
  Legend: () => null,
  ResponsiveContainer: ({ children }: { children?: ReactNode }) => <div>{children}</div>,
  Tooltip: ({ content }: { content?: ReactElement }) => {
    if (!content) return null;
    const Content = content.type as ComponentType<Record<string, unknown>>;
    return (
      <Content
        {...content.props}
        active
        label="23:00"
        payload={[
          { dataKey: 's0', value: 0 },
          { dataKey: 's1', value: 6 },
        ]}
      />
    );
  },
  XAxis: () => null,
  YAxis: () => null,
}));

vi.mock('@/lib/api/admin', () => ({
  getRoutewiseDecisions: vi.fn(),
}));

import { getRoutewiseDecisions } from '@/lib/api/admin';
import type { RoutewiseDecisionsResponse } from '@/lib/api/admin';

const emptyDecisions: RoutewiseDecisionsResponse = {
  model_id: 'minimax-fast',
  range: '24h',
  bucket_seconds: 3600,
  total_requests: 0,
  selection_share: [],
  hedge_summary: {
    hedged: 0,
    hedge_rate: 0,
    backup_won: 0,
    backup_win_rate: 0,
  },
  buckets: [],
};

const decisions: RoutewiseDecisionsResponse = {
  model_id: 'minimax-fast',
  range: '24h',
  bucket_seconds: 3600,
  total_requests: 20,
  selection_share: [
    { endpoint: 'minimax-fast:openrouter[wandb]-api', provider_type: 'on_demand', count: 10 },
    {
      endpoint: 'minimax-fast:openrouter[minimax/highspeed]-api',
      provider_type: 'concurrency',
      count: 10,
    },
  ],
  // hedge_rate 4/20 = 20.0%; backup_win_rate 2/4 = 50.0%; median 975 ms.
  hedge_summary: {
    hedged: 4,
    hedge_rate: 0.2,
    backup_won: 2,
    backup_win_rate: 0.5,
  },
  buckets: [
    {
      bucket_start: '2026-07-01T13:00:00+00:00',
      counts: {
        'minimax-fast:openrouter[wandb]-api': 6,
        'minimax-fast:openrouter[minimax/highspeed]-api': 4,
      },
      hedge: { not_hedged: 8, hedged_primary_won: 1, hedged_backup_won: 1 },
    },
    {
      bucket_start: '2026-07-01T14:00:00+00:00',
      counts: {
        'minimax-fast:openrouter[wandb]-api': 4,
        'minimax-fast:openrouter[minimax/highspeed]-api': 6,
      },
      hedge: { not_hedged: 8, hedged_primary_won: 1, hedged_backup_won: 1 },
    },
  ],
};

describe('RoutewiseDecisionsPanel', () => {
  afterEach(() => {
    cleanup();
  });

  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(getRoutewiseDecisions).mockResolvedValue(decisions);
  });

  it('renders only non-zero distribution tooltip rows', async () => {
    render(<RoutewiseDecisionsPanel modelId="minimax-fast" />);

    const tooltip = await screen.findByTestId('routewise-distribution-tooltip');
    expect(within(tooltip).queryByText('openrouter[wandb]')).not.toBeInTheDocument();
    expect(within(tooltip).getByText('openrouter[minimax/highspeed]')).toBeInTheDocument();
    expect(within(tooltip).getByText('6')).toBeInTheDocument();
  });

  it('renders hedge KPIs gracefully when nothing hedged', async () => {
    vi.mocked(getRoutewiseDecisions).mockResolvedValue(emptyDecisions);

    render(<RoutewiseDecisionsPanel modelId="minimax-fast" />);

    const kpis = await screen.findByTestId('hedge-kpis');
    // hedged == 0 -> win rate dash.
    expect(kpis).toHaveTextContent('hedge rate 0.0%');
    expect(kpis).toHaveTextContent('backup win rate —');
    expect(screen.getByText('No hedging activity in this window.')).toBeInTheDocument();
  });

  it('ignores a stale out-of-order response after changing the range', async () => {
    let resolve24h!: (value: RoutewiseDecisionsResponse) => void;
    const pending24h = new Promise<RoutewiseDecisionsResponse>((resolve) => {
      resolve24h = resolve;
    });
    vi.mocked(getRoutewiseDecisions).mockImplementation((_modelId, range) => {
      if (range === '24h') return pending24h;
      return Promise.resolve(decisions);
    });

    render(<RoutewiseDecisionsPanel modelId="minimax-fast" />);
    fireEvent.click(screen.getByRole('button', { name: '7d' }));

    expect(await screen.findByTestId('selection-share-summary')).toHaveTextContent(
      'on_demand 50% · concurrency 50%',
    );

    // Late 24h empty response must not overwrite the newer 7d data.
    resolve24h(emptyDecisions);
    await waitFor(() =>
      expect(screen.getByTestId('selection-share-summary')).toHaveTextContent(
        'on_demand 50% · concurrency 50%',
      ),
    );
    expect(screen.queryByText('No RouteWise decisions in this window.')).not.toBeInTheDocument();
  });

  it.each([
    ['range', () => fireEvent.click(screen.getByRole('button', { name: '7d' }))],
    ['model', (show: (modelId: string) => void) => show('glm-4.6')],
  ])('drops the figures of the previous %s, also when the next read fails', async (_, change) => {
    const { rerender } = render(<RoutewiseDecisionsPanel modelId="minimax-fast" />);
    await screen.findByTestId('selection-share-summary');
    expect(screen.getByTestId('hedge-kpis')).toHaveTextContent('hedge rate 20.0%');

    let fail!: (reason: Error) => void;
    vi.mocked(getRoutewiseDecisions).mockReturnValueOnce(
      new Promise((_resolve, reject) => {
        fail = reject;
      }),
    );
    change((modelId) => rerender(<RoutewiseDecisionsPanel modelId={modelId} />));

    expect(screen.queryByTestId('selection-share-summary')).not.toBeInTheDocument();
    expect(screen.getByTestId('hedge-kpis')).toHaveTextContent('hedge rate —');
    // Nothing is known yet: not the same as a window without decisions.
    expect(screen.queryByText('No RouteWise decisions in this window.')).not.toBeInTheDocument();

    fail(new Error('gateway down'));
    expect(await screen.findByText('gateway down')).toBeInTheDocument();
    expect(screen.queryByTestId('selection-share-summary')).not.toBeInTheDocument();
    expect(screen.queryByText('No RouteWise decisions in this window.')).not.toBeInTheDocument();
  });

  it('keeps the figures while the same selection is refreshed', async () => {
    render(<RoutewiseDecisionsPanel modelId="minimax-fast" />);
    await screen.findByTestId('selection-share-summary');
    vi.mocked(getRoutewiseDecisions).mockRejectedValueOnce(new Error('gateway down'));

    fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));

    expect(await screen.findByText('gateway down')).toBeInTheDocument();
    expect(screen.getByTestId('selection-share-summary')).toBeInTheDocument();
  });
});

describe('fillBucketGaps', () => {
  const emptyHedge = { not_hedged: 0, hedged_primary_won: 0, hedged_backup_won: 0 };

  it('returns the input unchanged when bucket_seconds is not positive', () => {
    const buckets = [{ bucket_start: '2026-07-01T13:00:00+00:00', counts: {}, hedge: emptyHedge }];
    expect(fillBucketGaps(buckets, 0, 24 * 3600, Date.now())).toBe(buckets);
  });
});
