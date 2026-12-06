// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { AdminRequestPerfGroup } from '@/lib/api/admin';
import { RequestPerformancePanel, routeKeyOf } from './RequestPerformancePanel';
import { bucketLabel, bucketWidthLabel, buildTrendPoints } from './EndpointTrendCharts';
import { chooseOption, openOptions } from '@/test-utils/select';

vi.mock('@/lib/api/admin', () => ({
  getRecentRequestsPerformance: vi.fn(),
  getRecentRequestsPerformanceTrend: vi.fn(),
}));

import { getRecentRequestsPerformance, getRecentRequestsPerformanceTrend } from '@/lib/api/admin';
import type { AdminRequestPerfTrendResponse } from '@/lib/api/admin';

function makeGroup(overrides: Partial<AdminRequestPerfGroup> = {}): AdminRequestPerfGroup {
  return {
    model_id: 'glm-4.6',
    endpoint_id: 'glm-4.6:local-12003',
    request_count: 120,
    ttft_ms: { count: 120, mean: 480.5, p10: 210, p50: 425, p90: 1250 },
    decode_throughput_tps: { count: 90, mean: 42.4, p10: 18.2, p50: 40.1, p90: 63.7 },
    prompt_tokens: { count: 118, mean: 12480, p10: 850, p50: 9200, p90: 31000 },
    cache_read_tokens: { count: 100, mean: 8000, p10: 0, p50: 6400.4, p90: 101000 },
    completion_tokens: { count: 118, mean: 412.3, p10: 40, p50: 300, p90: 1_300_000 },
    ...overrides,
  };
}

function rowCells(endpointId: string): string[] {
  const cell = screen.getByText(endpointId);
  const row = cell.closest('tr');
  if (!row) throw new Error(`no row for endpoint ${endpointId}`);
  return within(row)
    .getAllByRole('cell')
    .map((td) => td.textContent ?? '');
}

function makeTrend(
  overrides: Partial<AdminRequestPerfTrendResponse> = {},
): AdminRequestPerfTrendResponse {
  const bucket = (hour: number, ttft: number | null, tps: number | null, requests: number) => ({
    start_time: `2026-06-30T${String(hour).padStart(2, '0')}:00:00.000Z`,
    request_count: requests,
    ttft_ms_mean: ttft,
    ttft_ms_p50: ttft,
    ttft_ms_p90: ttft === null ? null : ttft * 2,
    decode_throughput_tps_mean: tps,
    decode_throughput_tps_p50: tps,
    decode_throughput_tps_p90: tps === null ? null : tps * 1.5,
  });
  return {
    generated_at: '2026-06-30T12:00:00.000Z',
    days: 1,
    bucket_minutes: 60,
    series: [
      {
        model_id: 'glm-4.6',
        endpoint_id: 'glm-4.6:local-12003',
        request_count: 30,
        buckets: [
          bucket(9, 200, 40, 10),
          bucket(10, null, null, 0),
          bucket(11, 220, 39, 10),
          bucket(12, 4000, 12, 10),
        ],
      },
    ],
    truncated: false,
    ...overrides,
  };
}

const defaultProps = {
  userFilter: '',
  sessionFilter: '',
  modelFilter: '',
  requestType: 'all' as const,
};

describe('RequestPerformancePanel', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(getRecentRequestsPerformance).mockResolvedValue({
      generated_at: '2026-06-30T12:00:00.000Z',
      days: 1,
      groups: [makeGroup()],
      truncated: false,
    });
    vi.mocked(getRecentRequestsPerformanceTrend).mockResolvedValue(makeTrend());
  });

  afterEach(cleanup);

  it('renders mean / median / P10 / P90 for each timing and each token count', async () => {
    render(<RequestPerformancePanel {...defaultProps} />);

    await screen.findByText('glm-4.6:local-12003');
    // model, endpoint, requests, then mean/median/p10/p90 of TTFT, decode,
    // input tokens, cached tokens and output tokens.
    expect(rowCells('glm-4.6:local-12003')).toEqual([
      'glm-4.6',
      'glm-4.6:local-12003',
      '120',
      '481ms',
      '425ms',
      '210ms',
      '1.3s',
      '42.4',
      '40.1',
      '18.2',
      '63.7',
      '12.5k',
      '9.2k',
      '850',
      '31.0k',
      '8.0k',
      '6.4k',
      '0',
      '101k',
      '412',
      '300',
      '40',
      '1.3M',
    ]);
  });

  it('heads the token columns after the timings', async () => {
    render(<RequestPerformancePanel {...defaultProps} />);

    await screen.findByText('glm-4.6:local-12003');
    const groups = screen
      .getAllByRole('columnheader')
      .filter((th) => th.getAttribute('colspan') === '4')
      .map((th) => th.textContent);
    expect(groups).toEqual([
      'TTFT',
      'Decode (tok/s)',
      'Input (tok)',
      'Cached (tok)',
      'Output (tok)',
    ]);
  });

  it('leaves the cached columns undefined for a route that never reports caching', async () => {
    vi.mocked(getRecentRequestsPerformance).mockResolvedValue({
      generated_at: '2026-06-30T12:00:00.000Z',
      days: 1,
      groups: [
        makeGroup({
          cache_read_tokens: { count: 0, mean: null, p10: null, p50: null, p90: null },
        }),
      ],
      truncated: false,
    });

    render(<RequestPerformancePanel {...defaultProps} />);

    await screen.findByText('glm-4.6:local-12003');
    const cells = rowCells('glm-4.6:local-12003');
    expect(cells.slice(11, 15)).toEqual(['12.5k', '9.2k', '850', '31.0k']);
    expect(cells.slice(15, 19)).toEqual(['—', '—', '—', '—']);
    expect(cells.slice(19)).toEqual(['412', '300', '40', '1.3M']);
  });

  it('shows no request shape for a gateway that does not send one', async () => {
    vi.mocked(getRecentRequestsPerformance).mockResolvedValue({
      generated_at: '2026-06-30T12:00:00.000Z',
      days: 1,
      groups: [
        makeGroup({
          prompt_tokens: undefined,
          cache_read_tokens: undefined,
          completion_tokens: undefined,
        }),
      ],
      truncated: false,
    });

    render(<RequestPerformancePanel {...defaultProps} />);

    await screen.findByText('glm-4.6:local-12003');
    const cells = rowCells('glm-4.6:local-12003');
    expect(cells.slice(7, 11)).toEqual(['42.4', '40.1', '18.2', '63.7']);
    expect(cells.slice(11)).toEqual(Array(12).fill('—'));
  });

  it('picks the token unit from the rounded figure', async () => {
    vi.mocked(getRecentRequestsPerformance).mockResolvedValue({
      generated_at: '2026-06-30T12:00:00.000Z',
      days: 1,
      groups: [
        makeGroup({
          prompt_tokens: { count: 5, mean: 999.6, p10: 999.4, p50: 99_960, p90: 999_960 },
        }),
      ],
      truncated: false,
    });

    render(<RequestPerformancePanel {...defaultProps} />);

    await screen.findByText('glm-4.6:local-12003');
    // mean, median, P10, P90: never "1000" or "1000k".
    expect(rowCells('glm-4.6:local-12003').slice(11, 15)).toEqual(['1.0k', '100k', '999', '1.0M']);
  });

  it('keeps each endpoint of a model as its own row', async () => {
    vi.mocked(getRecentRequestsPerformance).mockResolvedValue({
      generated_at: '2026-06-30T12:00:00.000Z',
      days: 1,
      groups: [
        makeGroup(),
        makeGroup({
          endpoint_id: 'glm-4.6:zai-api',
          request_count: 40,
          ttft_ms: { count: 40, mean: 2100, p10: 1500, p50: 2000, p90: 3100 },
          decode_throughput_tps: { count: 40, mean: 21, p10: 12, p50: 20, p90: 30 },
        }),
      ],
      truncated: false,
    });

    render(<RequestPerformancePanel {...defaultProps} />);

    await screen.findByText('glm-4.6:zai-api');
    expect(screen.getAllByText('glm-4.6')).toHaveLength(2);
    expect(rowCells('glm-4.6:zai-api').slice(2, 11)).toEqual([
      '40',
      '2.1s',
      '2.0s',
      '1.5s',
      '3.1s',
      '21.0',
      '20.0',
      '12.0',
      '30.0',
    ]);
  });

  it('renders a metric with no samples as undefined rather than zeros', async () => {
    vi.mocked(getRecentRequestsPerformance).mockResolvedValue({
      generated_at: '2026-06-30T12:00:00.000Z',
      days: 1,
      groups: [
        makeGroup({
          // Every response decoded faster than the throughput floor: traffic
          // and TTFT are real, throughput is not measurable.
          decode_throughput_tps: { count: 0, mean: null, p10: null, p50: null, p90: null },
        }),
      ],
      truncated: false,
    });

    render(<RequestPerformancePanel {...defaultProps} />);

    await screen.findByText('glm-4.6:local-12003');
    expect(rowCells('glm-4.6:local-12003').slice(7, 11)).toEqual(['—', '—', '—', '—']);
  });

  it('forwards the tab filters to the API', async () => {
    render(
      <RequestPerformancePanel
        userFilter="ada@example.com"
        sessionFilter="sess-7"
        modelFilter="glm"
        requestType="chat"
      />,
    );

    await waitFor(() =>
      expect(getRecentRequestsPerformance).toHaveBeenCalledWith({
        // Its own window, not the tab's lookback — which the panel is not given.
        hours: 1,
        userId: 'ada@example.com',
        // Without this the summary would keep averaging every other
        // conversation into the numbers beside a session-filtered table.
        sessionId: 'sess-7',
        modelId: 'glm',
        requestType: 'chat',
        refresh: false,
      }),
    );
  });

  it('measures its own 1h window rather than the tab lookback', async () => {
    render(<RequestPerformancePanel {...defaultProps} />);

    // The tab's selector runs to 90 days, and a mean that wide averages away the
    // load swings this panel exists to show — so the window is the panel's own,
    // and the copy says which one it is.
    await waitFor(() =>
      expect(getRecentRequestsPerformance).toHaveBeenCalledWith(
        expect.objectContaining({ hours: 1 }),
      ),
    );
    expect(screen.getByText(/over the last 1h/)).toBeInTheDocument();
  });

  it('lets the admin choose the window, sending hours below a day', async () => {
    render(<RequestPerformancePanel {...defaultProps} />);
    await waitFor(() => expect(getRecentRequestsPerformance).toHaveBeenCalledTimes(1));
    // The default hour asks in hours and never sends days.
    const hourCall = vi.mocked(getRecentRequestsPerformance).mock.calls[0][0];
    expect(hourCall).toMatchObject({ hours: 1 });
    expect(hourCall).not.toHaveProperty('days');

    chooseOption('Performance window', '24h');
    await waitFor(() => expect(getRecentRequestsPerformance).toHaveBeenCalledTimes(2));
    const dayCall = vi.mocked(getRecentRequestsPerformance).mock.calls[1][0];
    expect(dayCall).toMatchObject({ days: 1 });
    expect(dayCall).not.toHaveProperty('hours');
    expect(await screen.findByText(/over the last 24h/)).toBeInTheDocument();

    // A route opened under the day charts the same day.
    fireEvent.click(await screen.findByRole('button', { name: /last 24h trend for/ }));
    await waitFor(() =>
      expect(getRecentRequestsPerformanceTrend).toHaveBeenCalledWith(
        expect.objectContaining({ days: 1 }),
      ),
    );

    chooseOption('Performance window', '7d');
    await waitFor(() => expect(getRecentRequestsPerformance).toHaveBeenCalledTimes(3));
    const weekCall = vi.mocked(getRecentRequestsPerformance).mock.calls[2][0];
    expect(weekCall).toMatchObject({ days: 7 });
    expect(weekCall).not.toHaveProperty('hours');
    // Changing the window closes the open route: its chart described the day.
    await waitFor(() => expect(screen.queryByTestId('endpoint-trend-ttft')).toBeNull());
  });

  it('offers no window longer than a week', () => {
    render(<RequestPerformancePanel {...defaultProps} />);
    const trigger = screen.getByRole('combobox', { name: 'Performance window' });
    const options = within(openOptions(trigger))
      .getAllByRole('option')
      .map((option) => option.textContent);
    expect(options).toEqual(['1h', '6h', '24h', '7d']);
  });

  it('reloads on a refresh key change and asks the backend to skip its cache', async () => {
    const { rerender } = render(<RequestPerformancePanel {...defaultProps} refreshKey={0} />);
    await waitFor(() => expect(getRecentRequestsPerformance).toHaveBeenCalledTimes(1));
    // A filter-driven load must ride the cache; only Refresh bypasses it.
    expect(getRecentRequestsPerformance).toHaveBeenLastCalledWith(
      expect.objectContaining({ refresh: false }),
    );

    rerender(<RequestPerformancePanel {...defaultProps} refreshKey={1} />);
    await waitFor(() => expect(getRecentRequestsPerformance).toHaveBeenCalledTimes(2));
    expect(getRecentRequestsPerformance).toHaveBeenLastCalledWith(
      expect.objectContaining({ refresh: true }),
    );

    // A later filter change is not a refresh, even though refreshKey stays at 1.
    rerender(<RequestPerformancePanel {...defaultProps} modelFilter="glm" refreshKey={1} />);
    await waitFor(() => expect(getRecentRequestsPerformance).toHaveBeenCalledTimes(3));
    expect(getRecentRequestsPerformance).toHaveBeenLastCalledWith(
      expect.objectContaining({ modelId: 'glm', refresh: false }),
    );
  });

  it('formats a whole-thousand throughput without a stray decimal', async () => {
    vi.mocked(getRecentRequestsPerformance).mockResolvedValue({
      generated_at: '2026-06-30T12:00:00.000Z',
      days: 1,
      groups: [
        makeGroup({
          // Float arithmetic upstream can land just off a round thousand.
          decode_throughput_tps: {
            count: 10,
            mean: 1000.0000000000001,
            p10: 1500,
            p50: 2000,
            p90: 2500.5,
          },
        }),
      ],
      truncated: false,
    });

    render(<RequestPerformancePanel {...defaultProps} />);

    await screen.findByText('glm-4.6:local-12003');
    expect(rowCells('glm-4.6:local-12003').slice(7, 11)).toEqual(['1k', '2k', '1.5k', '2.5k']);
  });

  it('notes that an outcome filter does not narrow the summary', async () => {
    render(<RequestPerformancePanel {...defaultProps} outcome="client_disconnect" />);

    expect(await screen.findByText(/not narrowed by/)).toBeInTheDocument();
  });

  it('discards a stale response that lands after a newer one', async () => {
    // The panel refetches as the admin edits filters, so responses can land out
    // of order. Without the sequence guard an older response overwrites the
    // newer rows and the table silently describes the wrong filter.
    function deferred() {
      let resolve!: (value: Awaited<ReturnType<typeof getRecentRequestsPerformance>>) => void;
      const promise = new Promise<Awaited<ReturnType<typeof getRecentRequestsPerformance>>>(
        (r) => (resolve = r),
      );
      return { promise, resolve };
    }
    const first = deferred();
    const second = deferred();
    vi.mocked(getRecentRequestsPerformance)
      .mockReturnValueOnce(first.promise)
      .mockReturnValueOnce(second.promise);

    const { rerender } = render(<RequestPerformancePanel {...defaultProps} />);
    await waitFor(() => expect(getRecentRequestsPerformance).toHaveBeenCalledTimes(1));

    rerender(<RequestPerformancePanel {...defaultProps} modelFilter="glm" />);
    await waitFor(() => expect(getRecentRequestsPerformance).toHaveBeenCalledTimes(2));

    // The newer request answers first...
    second.resolve({
      generated_at: '2026-06-30T12:00:00.000Z',
      days: 1,
      groups: [makeGroup({ endpoint_id: 'newer-endpoint' })],
      truncated: false,
    });
    await screen.findByText('newer-endpoint');

    // ...then the older one arrives late and must be ignored.
    first.resolve({
      generated_at: '2026-06-30T12:00:00.000Z',
      days: 1,
      groups: [makeGroup({ endpoint_id: 'stale-endpoint' })],
      truncated: false,
    });
    await waitFor(() => expect(screen.getByText('newer-endpoint')).toBeInTheDocument());
    expect(screen.queryByText('stale-endpoint')).not.toBeInTheDocument();
  });

  it('shows an empty state when nothing matched', async () => {
    vi.mocked(getRecentRequestsPerformance).mockResolvedValue({
      generated_at: '2026-06-30T12:00:00.000Z',
      days: 1,
      groups: [],
      truncated: false,
    });

    render(<RequestPerformancePanel {...defaultProps} />);

    expect(await screen.findByText(/No streaming requests matched/)).toBeInTheDocument();
  });

  it('reports a load failure inline', async () => {
    vi.mocked(getRecentRequestsPerformance).mockRejectedValue(new Error('boom'));

    render(<RequestPerformancePanel {...defaultProps} />);

    expect(await screen.findByText(/Failed to load per-endpoint performance: boom/)).toBeVisible();
  });

  it('says when the group list was capped', async () => {
    vi.mocked(getRecentRequestsPerformance).mockResolvedValue({
      generated_at: '2026-06-30T12:00:00.000Z',
      days: 1,
      groups: [makeGroup()],
      truncated: true,
    });

    render(<RequestPerformancePanel {...defaultProps} />);

    expect(await screen.findByText(/busiest model\/endpoint pairs/)).toBeInTheDocument();
  });
});

describe('RequestPerformancePanel trends', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(getRecentRequestsPerformance).mockResolvedValue({
      generated_at: '2026-06-30T12:00:00.000Z',
      days: 1,
      groups: [makeGroup(), makeGroup({ endpoint_id: 'glm-4.6:zai-api' })],
      truncated: false,
    });
    vi.mocked(getRecentRequestsPerformanceTrend).mockResolvedValue(makeTrend());
  });

  afterEach(cleanup);

  async function expandFirstRow() {
    const row = (await screen.findByText('glm-4.6:local-12003')).closest('tr');
    if (!row) throw new Error('no row');
    fireEvent.click(row);
    return row;
  }

  it('does not fetch the trend until a route is opened', async () => {
    render(<RequestPerformancePanel {...defaultProps} />);
    await screen.findByText('glm-4.6:local-12003');

    expect(getRecentRequestsPerformanceTrend).not.toHaveBeenCalled();

    await expandFirstRow();
    await waitFor(() =>
      expect(getRecentRequestsPerformanceTrend).toHaveBeenCalledWith({
        hours: 1,
        userId: undefined,
        modelId: undefined,
        requestType: undefined,
        // The exact route, so a quiet one outside the busiest N still charts.
        servedModel: 'glm-4.6',
        servedEndpoint: 'glm-4.6:local-12003',
        refresh: false,
      }),
    );
  });

  it('renders both charts for the opened route', async () => {
    render(<RequestPerformancePanel {...defaultProps} />);
    await expandFirstRow();

    // One card per metric — never one chart with two y scales, since ms and
    // tok/s share no axis. recharts itself does not lay out under jsdom, so the
    // series mapping is asserted directly in the buildTrendPoints tests below.
    expect(await screen.findByTestId('endpoint-trend-ttft')).toBeInTheDocument();
    expect(screen.getByTestId('endpoint-trend-throughput')).toBeInTheDocument();
    // The summary line reports how much of the window actually had traffic.
    expect(screen.getByText(/3 of 4 hourly buckets/)).toBeInTheDocument();
  });

  it('fetches each route once and reuses it when reopened', async () => {
    render(<RequestPerformancePanel {...defaultProps} />);
    const row = await expandFirstRow();
    await screen.findByTestId('endpoint-trend-ttft');
    expect(getRecentRequestsPerformanceTrend).toHaveBeenCalledTimes(1);

    // Collapse and reopen: served from what was already fetched.
    fireEvent.click(row);
    fireEvent.click(row);
    await screen.findByTestId('endpoint-trend-ttft');
    expect(getRecentRequestsPerformanceTrend).toHaveBeenCalledTimes(1);
  });

  it('charts a route the busiest-N response would have dropped', async () => {
    // The summary lists far more routes than the trend response caps at, so the
    // client asks for the one it opened rather than filtering a global response.
    vi.mocked(getRecentRequestsPerformanceTrend).mockResolvedValue(
      makeTrend({
        series: [{ ...makeTrend().series[0], model_id: 'glm-4.6', endpoint_id: 'glm-4.6:zai-api' }],
      }),
    );
    render(<RequestPerformancePanel {...defaultProps} />);

    const quiet = (await screen.findByText('glm-4.6:zai-api')).closest('tr');
    fireEvent.click(quiet!);

    expect(await screen.findByTestId('endpoint-trend-ttft')).toBeInTheDocument();
    expect(getRecentRequestsPerformanceTrend).toHaveBeenCalledWith(
      expect.objectContaining({ servedEndpoint: 'glm-4.6:zai-api' }),
    );
  });

  it('keeps two models that share an endpoint id apart', async () => {
    // Legacy rows fall back to the provider label, so one endpoint id can belong
    // to two models. Expanding one must not open — or mis-label — the other.
    vi.mocked(getRecentRequestsPerformance).mockResolvedValue({
      generated_at: '2026-06-30T12:00:00.000Z',
      days: 1,
      groups: [
        makeGroup({ model_id: 'model-a', endpoint_id: 'openai' }),
        makeGroup({ model_id: 'model-b', endpoint_id: 'openai' }),
      ],
      truncated: false,
    });
    vi.mocked(getRecentRequestsPerformanceTrend).mockResolvedValue(
      makeTrend({
        series: [{ ...makeTrend().series[0], model_id: 'model-a', endpoint_id: 'openai' }],
      }),
    );
    render(<RequestPerformancePanel {...defaultProps} />);

    const rows = await screen.findAllByText('openai');
    fireEvent.click(rows[0].closest('tr')!);

    await screen.findByTestId('endpoint-trend-ttft');
    // Exactly one row opened, and it asked for model-a's series specifically.
    expect(screen.getAllByTestId('endpoint-trend-ttft')).toHaveLength(1);
    expect(getRecentRequestsPerformanceTrend).toHaveBeenCalledWith(
      expect.objectContaining({ servedModel: 'model-a', servedEndpoint: 'openai' }),
    );
  });

  it('discards a trend that arrives after the filters moved on', async () => {
    // Without a guard the late response repopulates the cache for the old
    // filters, and reopening the row then shows measurements from a window the
    // admin is no longer looking at.
    let resolveFirst!: (value: AdminRequestPerfTrendResponse) => void;
    const pending = new Promise<AdminRequestPerfTrendResponse>((r) => (resolveFirst = r));
    vi.mocked(getRecentRequestsPerformanceTrend).mockReturnValueOnce(pending);

    const { rerender } = render(<RequestPerformancePanel {...defaultProps} />);
    await expandFirstRow();
    await waitFor(() => expect(getRecentRequestsPerformanceTrend).toHaveBeenCalledTimes(1));

    // Filters move while that request is still in flight.
    rerender(<RequestPerformancePanel {...defaultProps} modelFilter="glm" />);
    await waitFor(() => expect(getRecentRequestsPerformance).toHaveBeenCalledTimes(2));
    resolveFirst(makeTrend());

    // Reopening must ask again for the new filters rather than serve the stale one.
    vi.mocked(getRecentRequestsPerformanceTrend).mockResolvedValue(makeTrend());
    await expandFirstRow();
    await waitFor(() => expect(getRecentRequestsPerformanceTrend).toHaveBeenCalledTimes(2));
    expect(getRecentRequestsPerformanceTrend).toHaveBeenLastCalledWith(
      expect.objectContaining({ modelId: 'glm' }),
    );
  });

  it('closes the trend and drops it when the filters change', async () => {
    const { rerender } = render(<RequestPerformancePanel {...defaultProps} />);
    await expandFirstRow();
    await screen.findByTestId('endpoint-trend-ttft');

    rerender(<RequestPerformancePanel {...defaultProps} modelFilter="glm" />);

    await waitFor(() =>
      expect(screen.queryByTestId('endpoint-trend-ttft')).not.toBeInTheDocument(),
    );
    // Re-opening asks again, since the cached trend described the old filters.
    await expandFirstRow();
    await waitFor(() => expect(getRecentRequestsPerformanceTrend).toHaveBeenCalledTimes(2));
    expect(getRecentRequestsPerformanceTrend).toHaveBeenLastCalledWith(
      expect.objectContaining({ modelId: 'glm' }),
    );
  });

  it('reports a trend failure without breaking the table', async () => {
    vi.mocked(getRecentRequestsPerformanceTrend).mockRejectedValue(new Error('nope'));
    render(<RequestPerformancePanel {...defaultProps} />);
    await expandFirstRow();

    expect(await screen.findByText(/Failed to load the trend: nope/)).toBeInTheDocument();
    expect(screen.getByText('glm-4.6:local-12003')).toBeInTheDocument();
  });

  it('says so when a route has no measurable samples in the window', async () => {
    vi.mocked(getRecentRequestsPerformanceTrend).mockResolvedValue(
      makeTrend({
        series: [
          {
            model_id: 'glm-4.6',
            endpoint_id: 'glm-4.6:local-12003',
            request_count: 4,
            buckets: [
              {
                start_time: '2026-06-30T09:00:00.000Z',
                request_count: 4,
                ttft_ms_mean: null,
                ttft_ms_p50: null,
                ttft_ms_p90: null,
                decode_throughput_tps_mean: null,
                decode_throughput_tps_p50: null,
                decode_throughput_tps_p90: null,
              },
            ],
          },
        ],
      }),
    );
    render(<RequestPerformancePanel {...defaultProps} />);
    await expandFirstRow();

    expect(await screen.findAllByText(/No measurable samples/)).toHaveLength(2);
  });
});

describe('buildTrendPoints', () => {
  it('carries a quiet bucket through as a gap rather than a zero', () => {
    const points = buildTrendPoints(makeTrend().series[0]);

    expect(points).toHaveLength(4);
    // The quiet 10:00 bucket keeps its slot on the axis with null values, so the
    // line breaks there instead of sloping across the gap.
    expect(points[1]).toMatchObject({
      ttft_p50: null,
      ttft_p90: null,
      tps_p50: null,
      tps_p90: null,
      requests: 0,
    });
    expect(points.map((p) => p.ttft_p50)).toEqual([200, null, 220, 4000]);
    expect(points.map((p) => p.tps_p50)).toEqual([40, null, 39, 12]);
    expect(points.map((p) => p.ttft_p90)).toEqual([400, null, 440, 8000]);
  });

  it('labels each point with its bucket start time in English', () => {
    const points = buildTrendPoints(makeTrend().series[0]);
    const expected = new Date('2026-06-30T09:00:00.000Z').toLocaleTimeString('en-US', {
      hour: '2-digit',
      minute: '2-digit',
    });

    expect(points[0].label).toBe(expected);
    expect(new Set(points.map((p) => p.label)).size).toBe(4);
  });
});

// Admin labels stay English regardless of the host locale; keep the local time zone.
describe('bucketLabel', () => {
  const iso = '2026-06-30T15:00:00.000Z';

  it('shows a clock time for a one-day window', () => {
    const label = bucketLabel(iso, 60, 1);
    expect(label).toBe(
      new Date(iso).toLocaleTimeString('en-US', { hour: '2-digit', minute: '2-digit' }),
    );
    expect(label).not.toMatch(/[A-Za-z]{3}\s\d/);
  });

  it('adds the date once the window spans days', () => {
    // 7d buckets are 6 hours wide, so four buckets a day would share a label.
    const label = bucketLabel(iso, 360, 7);
    const date = new Date(iso).toLocaleDateString('en-US', { month: 'short', day: 'numeric' });
    expect(label).toContain(date);
    expect(label).toContain(
      new Date(iso).toLocaleTimeString('en-US', { hour: '2-digit', minute: '2-digit' }),
    );
  });

  it('drops the time for day-wide buckets', () => {
    // Every 30/90d bucket starts at midnight; the time carries no information.
    const label = bucketLabel(iso, 1440, 30);
    expect(label).toBe(
      new Date(iso).toLocaleDateString('en-US', { month: 'short', day: 'numeric' }),
    );
  });

  it('labels every bucket of a 30-day window distinctly', () => {
    const labels = Array.from({ length: 5 }, (_, i) =>
      bucketLabel(`2026-06-${String(20 + i).padStart(2, '0')}T00:00:00.000Z`, 1440, 30),
    );
    expect(new Set(labels).size).toBe(labels.length);
  });
});

describe('RequestPerformancePanel trend state isolation', () => {
  function deferred<T>() {
    let resolve!: (value: T) => void;
    let reject!: (reason?: unknown) => void;
    const promise = new Promise<T>((res, rej) => {
      resolve = res;
      reject = rej;
    });
    return { promise, resolve, reject };
  }

  beforeEach(() => {
    // reset, not clear: clearAllMocks leaves queued *Once values in place, so an
    // unconsumed promise from an earlier test would be handed to the first call
    // here and the test would assert against the wrong response.
    vi.mocked(getRecentRequestsPerformance).mockReset();
    vi.mocked(getRecentRequestsPerformanceTrend).mockReset();
    vi.clearAllMocks();
    vi.mocked(getRecentRequestsPerformance).mockResolvedValue({
      generated_at: '2026-06-30T12:00:00.000Z',
      days: 1,
      groups: [makeGroup(), makeGroup({ endpoint_id: 'glm-4.6:zai-api' })],
      truncated: false,
    });
    vi.mocked(getRecentRequestsPerformanceTrend).mockResolvedValue(makeTrend());
  });

  afterEach(cleanup);

  const rowFor = (endpoint: string) => screen.getByText(endpoint).closest('tr')!;

  it("keeps one route's pending state from clearing another's", async () => {
    const first = deferred<AdminRequestPerfTrendResponse>();
    const second = deferred<AdminRequestPerfTrendResponse>();
    vi.mocked(getRecentRequestsPerformanceTrend)
      .mockReturnValueOnce(first.promise)
      .mockReturnValueOnce(second.promise);

    render(<RequestPerformancePanel {...defaultProps} />);
    await screen.findByText('glm-4.6:local-12003');

    fireEvent.click(rowFor('glm-4.6:local-12003'));
    fireEvent.click(rowFor('glm-4.6:zai-api'));
    await waitFor(() => expect(getRecentRequestsPerformanceTrend).toHaveBeenCalledTimes(2));

    // The first route answers while the second is still in flight.
    first.resolve(makeTrend());
    await waitFor(() => expect(screen.getByText(/Loading trend/)).toBeInTheDocument());

    // The still-pending route must not have flipped to "no traffic", and
    // reopening it must not fire a duplicate of an expensive query.
    expect(screen.queryByText(/No measurable traffic/)).not.toBeInTheDocument();
    fireEvent.click(rowFor('glm-4.6:zai-api'));
    fireEvent.click(rowFor('glm-4.6:zai-api'));
    expect(getRecentRequestsPerformanceTrend).toHaveBeenCalledTimes(2);

    second.resolve(
      makeTrend({ series: [{ ...makeTrend().series[0], endpoint_id: 'glm-4.6:zai-api' }] }),
    );
    await waitFor(() => expect(screen.queryByText(/Loading trend/)).not.toBeInTheDocument());
  });

  it("keeps one route's failure off another route", async () => {
    // Only one route is expanded at a time, so a shared error marker shows
    // through on the *next* route opened after a failure, not beside it.
    vi.mocked(getRecentRequestsPerformanceTrend)
      .mockRejectedValueOnce(new Error('boom'))
      .mockResolvedValueOnce(
        makeTrend({ series: [{ ...makeTrend().series[0], endpoint_id: 'glm-4.6:zai-api' }] }),
      );

    render(<RequestPerformancePanel {...defaultProps} />);
    await screen.findByText('glm-4.6:local-12003');

    fireEvent.click(rowFor('glm-4.6:local-12003'));
    expect(await screen.findByText(/Failed to load the trend: boom/)).toBeInTheDocument();

    // The next route charts normally rather than inheriting that error.
    fireEvent.click(rowFor('glm-4.6:zai-api'));
    expect(await screen.findByTestId('endpoint-trend-ttft')).toBeInTheDocument();
    expect(screen.queryByText(/Failed to load the trend/)).not.toBeInTheDocument();

    // Reopening the failed route retries rather than serving the old failure:
    // nothing was cached for it, so a transient error is not sticky.
    const callsBefore = vi.mocked(getRecentRequestsPerformanceTrend).mock.calls.length;
    fireEvent.click(rowFor('glm-4.6:local-12003'));
    await waitFor(() =>
      expect(vi.mocked(getRecentRequestsPerformanceTrend).mock.calls.length).toBe(callsBefore + 1),
    );
    expect(screen.queryByText(/Failed to load the trend/)).not.toBeInTheDocument();
  });

  it("does not show a failed route's error on a route that simply has no data", async () => {
    // The discriminating case: the second route renders no chart either, so a
    // shared error marker would surface the first route's failure here instead
    // of the honest "no traffic" message.
    vi.mocked(getRecentRequestsPerformanceTrend)
      .mockRejectedValueOnce(new Error('boom'))
      .mockResolvedValueOnce(makeTrend({ series: [] }));

    render(<RequestPerformancePanel {...defaultProps} />);
    await screen.findByText('glm-4.6:local-12003');

    fireEvent.click(rowFor('glm-4.6:local-12003'));
    expect(await screen.findByText(/Failed to load the trend: boom/)).toBeInTheDocument();

    fireEvent.click(rowFor('glm-4.6:zai-api'));
    expect(await screen.findByText(/No measurable traffic for this route/)).toBeInTheDocument();
    expect(screen.queryByText(/Failed to load the trend/)).not.toBeInTheDocument();
  });

  it('asks the backend for fresh numbers on the first trend after a Refresh', async () => {
    const { rerender } = render(<RequestPerformancePanel {...defaultProps} refreshKey={0} />);
    await screen.findByText('glm-4.6:local-12003');
    fireEvent.click(rowFor('glm-4.6:local-12003'));
    await waitFor(() =>
      expect(getRecentRequestsPerformanceTrend).toHaveBeenLastCalledWith(
        expect.objectContaining({ refresh: false }),
      ),
    );

    // Refresh: the summary bypasses the backend's ~20s cache, and the trend
    // opened afterwards must not come back older than the summary above it.
    rerender(<RequestPerformancePanel {...defaultProps} refreshKey={1} />);
    await waitFor(() => expect(getRecentRequestsPerformance).toHaveBeenCalledTimes(2));
    fireEvent.click(rowFor('glm-4.6:local-12003'));
    await waitFor(() =>
      expect(getRecentRequestsPerformanceTrend).toHaveBeenLastCalledWith(
        expect.objectContaining({ refresh: true }),
      ),
    );
  });
});

describe('routeKeyOf', () => {
  it('does not collide when an identifier contains the separator', () => {
    // An admin-supplied route_id becomes the endpoint id verbatim, so neither
    // half is safe to join with a plain delimiter.
    expect(routeKeyOf({ model_id: 'a|b', endpoint_id: 'c' })).not.toBe(
      routeKeyOf({ model_id: 'a', endpoint_id: 'b|c' }),
    );
  });

  it('is stable for the same route', () => {
    expect(routeKeyOf({ model_id: 'glm-4.6', endpoint_id: 'glm-4.6:local-12003' })).toBe(
      routeKeyOf({ model_id: 'glm-4.6', endpoint_id: 'glm-4.6:local-12003' }),
    );
  });
});

describe('bucketWidthLabel', () => {
  it('names each trend bucket width in words', () => {
    expect(bucketWidthLabel(5)).toBe('5-minute');
    expect(bucketWidthLabel(15)).toBe('15-minute');
    expect(bucketWidthLabel(60)).toBe('hourly');
    expect(bucketWidthLabel(360)).toBe('6-hour');
    expect(bucketWidthLabel(1440)).toBe('daily');
  });
});
