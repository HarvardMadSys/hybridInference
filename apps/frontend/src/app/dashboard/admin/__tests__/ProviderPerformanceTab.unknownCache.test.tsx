// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, onTestFinished, vi } from 'vitest';

import { type AdminTtftScatterPoint, getTtftScatter } from '@/lib/api/admin';
import { ProviderPerformanceTab } from '../ProviderPerformanceTab';

/** What each part of the scatter chart was last given. */
const given = vi.hoisted(() => new Map<string, Record<string, unknown>>());

vi.mock('recharts', () => ({
  CartesianGrid: () => null,
  Legend: () => null,
  Line: ({ name }: { name?: string }) => (name ? <span>{name}</span> : null),
  LineChart: ({ children }: { children?: React.ReactNode }) => <div>{children}</div>,
  ReferenceArea: () => <div data-testid="selection" />,
  ResponsiveContainer: ({ children }: { children?: React.ReactNode }) => <div>{children}</div>,
  // Expose each series' points so a test can see which class a point landed in.
  Scatter: (props: { name: string; data: { prompt_tokens: number }[] }) => {
    given.set(props.name, props);
    return (
      <div
        data-testid="scatter-series"
        data-name={props.name}
        data-prompt-tokens={props.data.map((p) => p.prompt_tokens).join(',')}
      />
    );
  },
  ScatterChart: ({ children }: { children?: React.ReactNode }) => <div>{children}</div>,
  Tooltip: () => null,
  XAxis: (props: object) => void given.set('x axis', { ...props }),
  YAxis: (props: object) => void given.set('y axis', { ...props }),
  ZAxis: () => null,
}));

// Every observability response describes a provider that reports NO cache
// usage at all: cache_eligible_count == 0. The component calls this more than
// once, so the mock is static rather than mockResolvedValueOnce.
vi.mock('@/lib/api/admin', async () => {
  const actual = await vi.importActual<typeof import('@/lib/api/admin')>('@/lib/api/admin');
  const emptyCacheTotals = {
    request_count: 20,
    error_count: 0,
    rate_limited_count: 0,
    timeout_count: 0,
    server_error_count: 0,
    cache_eligible_count: 0,
    cache_hit_count: 0,
    input_tokens: 1200,
    cache_eligible_input_tokens: 0,
    cache_read_tokens: 0,
    cache_write_tokens: 0,
  };
  return {
    ...actual,
    getProviderStats: vi.fn(async () => ({
      providers: ['sglang'],
      pairs: [{ provider: 'sglang', model_id: 'deepseek-v4.1-flash' }],
      window_providers: ['sglang'],
      provider_display_names: { sglang: 'SGLang' },
      rows: [],
    })),
    getProviderObservability: vi.fn(async () => ({
      provider: 'sglang',
      provider_display_name: 'SGLang',
      window: { from: '2026-06-02T00:00:00.000Z', to: '2026-06-03T00:00:00.000Z' },
      bucket_minutes: 60,
      totals: emptyCacheTotals,
      buckets: [],
      error_types: [],
    })),
    getTtftScatter: vi.fn(async () => ({ models: [] })),
  };
});

afterEach(() => {
  cleanup();
});

describe('ProviderPerformanceTab TTFT scatter with unknown cache usage', () => {
  function point(prompt_tokens: number, cache_hit: boolean | null): AdminTtftScatterPoint {
    return { prompt_tokens, ttft_ms: 100, cache_hit, timestamp: '2026-06-02T12:00:00.000Z' };
  }

  function serveScatter(points: AdminTtftScatterPoint[]) {
    const original = vi.mocked(getTtftScatter).getMockImplementation()!;
    vi.mocked(getTtftScatter).mockImplementation(async () => ({
      generated_at: '2026-06-03T00:00:00.000Z',
      models: [{ model_id: 'deepseek-v4.1-flash', provider: 'sglang', points }],
      refreshing: false,
    }));
    onTestFinished(() => {
      vi.mocked(getTtftScatter).mockImplementation(original);
    });
  }

  async function seriesPromptTokens(): Promise<Record<string, string>> {
    const series = await screen.findAllByTestId('scatter-series');
    return Object.fromEntries(
      series.map((s) => [s.dataset.name ?? '', s.dataset.promptTokens ?? '']),
    );
  }

  it('plots and counts unknown points apart from hits and measured misses', async () => {
    serveScatter([
      point(100, true),
      point(200, false),
      point(300, null),
      point(400, true),
      point(500, null),
      point(600, null),
    ]);
    render(<ProviderPerformanceTab />);

    expect(await screen.findByText('Cache hit (2)')).toBeInTheDocument();
    expect(screen.getByText('Measured miss (1)')).toBeInTheDocument();
    expect(screen.getByText('Unknown (3)')).toBeInTheDocument();
    // An observed zero is a measured miss, not "no cache".
    expect(screen.queryByText(/^No cache/)).not.toBeInTheDocument();

    expect(await seriesPromptTokens()).toEqual({
      'Cache hit': '100,400',
      'Measured miss': '200',
      Unknown: '300,500,600',
    });
  });

  it('gives the chart nothing new to draw but the selection while one is dragged', async () => {
    const rect = { left: 0, top: 0, width: 560, height: 260 } as DOMRect;
    const measured = vi.spyOn(Element.prototype, 'getBoundingClientRect').mockReturnValue(rect);
    onTestFinished(() => measured.mockRestore());
    serveScatter([point(100, true), point(200, false), point(9000, null)]);
    render(<ProviderPerformanceTab />);
    const [series] = await screen.findAllByTestId('scatter-series');

    const before = new Map(given);
    fireEvent.mouseDown(series, { clientX: 100, clientY: 40 });
    fireEvent.mouseMove(series, { clientX: 200, clientY: 90 });
    expect(screen.getByTestId('selection')).toBeInTheDocument();
    // Recharts draws every point again for a property that is another object.
    for (const [part, props] of before) {
      for (const [name, value] of Object.entries(props)) {
        expect(given.get(part)![name], `${name} of ${part}`).toBe(value);
      }
    }
  });
});
