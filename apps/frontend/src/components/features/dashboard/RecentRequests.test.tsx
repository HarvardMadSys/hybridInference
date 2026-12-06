// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import type { RecentRequestItem } from '@/lib/api/user';
import { RecentRequests } from './RecentRequests';

vi.mock('@/lib/hooks', () => ({
  useRecentRequests: vi.fn(),
  // One key: no filter is offered, and the default for every test below.
  useApiKeys: vi.fn(() => ({ data: { keys: [] } })),
}));

afterEach(() => {
  cleanup();
});

function makeRequest(overrides: Partial<RecentRequestItem> = {}): RecentRequestItem {
  return {
    request_id: 'req_1234567890abcdefghijklmnop',
    model_id: 'claude-sonnet',
    provider: 'anthropic',
    timestamp: '2026-05-06T12:00:00.000Z',
    status_code: 200,
    latency_ms: 2200,
    ttft_ms: 700,
    stream: true,
    prompt_tokens: 1200,
    completion_tokens: 301,
    reasoning_tokens: 64,
    cache_read_tokens: 80,
    cache_write_tokens: 20,
    total_tokens: 1665,
    cost_usd: 0.0234,
    error: null,
    ...overrides,
  };
}

describe('RecentRequests', () => {
  it('shows a structured detail panel when a row is opened', async () => {
    const { useRecentRequests } = await import('@/lib/hooks');
    vi.mocked(useRecentRequests).mockReturnValue({
      data: {
        requests: [makeRequest()],
        total: 1,
        limit: 20,
        offset: 0,
      },
      isLoading: false,
      error: null,
    } as ReturnType<typeof useRecentRequests>);

    render(<RecentRequests />);

    expect(screen.queryByText('Request Details')).not.toBeInTheDocument();

    fireEvent.click(screen.getAllByText('claude-sonnet')[0]);

    expect(screen.getByText('Request Details')).toBeInTheDocument();
    // Full model ID is surfaced in the detail panel (row cell + DetailStat value)
    // so touch users can read it even though the row tooltip is hover-only.
    expect(screen.getAllByText('claude-sonnet')).toHaveLength(2);
    expect(screen.getByText('req_1234567890abcdefghijklmnop')).toBeInTheDocument();
    expect(screen.getByText('Anthropic')).toBeInTheDocument();
    expect(screen.getByText('Latency')).toBeInTheDocument();
    expect(screen.getByText('2.2s')).toBeInTheDocument();
    expect(screen.getByText('TTFT')).toBeInTheDocument();
    expect(screen.getByText('700ms')).toBeInTheDocument();
    expect(screen.getByText('Streaming')).toBeInTheDocument();
    expect(screen.getByText('Enabled')).toBeInTheDocument();
    expect(screen.getByText('Prompt / Output')).toBeInTheDocument();
    expect(screen.getByText('1.2k / 301')).toBeInTheDocument();

    fireEvent.click(screen.getAllByText('claude-sonnet')[0]);

    expect(screen.queryByText('Request Details')).not.toBeInTheDocument();
  });

  it('shows RouteWise decision metadata in the detail panel', async () => {
    const { useRecentRequests } = await import('@/lib/hooks');
    vi.mocked(useRecentRequests).mockReturnValue({
      data: {
        requests: [
          makeRequest({
            routewise: {
              selected_provider_type: 'on_demand',
              selected_provider: 'openai',
              selected_endpoint_id: 'openai:key-1',
              hedging_triggered: true,
              hedge_backup_provider: 'anthropic',
              backup_won: false,
            },
          }),
        ],
        total: 1,
        limit: 20,
        offset: 0,
      },
      isLoading: false,
      error: null,
    } as ReturnType<typeof useRecentRequests>);

    render(<RecentRequests />);

    fireEvent.click(screen.getAllByText('claude-sonnet')[0]);

    expect(screen.getByText('RouteWise')).toBeInTheDocument();
    expect(screen.getByText('on_demand: openai; hedge -> anthropic')).toBeInTheDocument();
  });

  it('shows cached tokens in the collapsed token summary', async () => {
    const { useRecentRequests } = await import('@/lib/hooks');
    vi.mocked(useRecentRequests).mockReturnValue({
      data: {
        requests: [makeRequest({ cache_read_tokens: 913, reasoning_tokens: null })],
        total: 1,
        limit: 20,
        offset: 0,
      },
      isLoading: false,
      error: null,
    } as ReturnType<typeof useRecentRequests>);

    render(<RecentRequests />);

    expect(screen.getByTitle('913 cached tokens')).toHaveTextContent('C 913');
  });

  it('keeps the horizontal scroll wrapper configured for smooth mobile scrolling', async () => {
    const { useRecentRequests } = await import('@/lib/hooks');
    vi.mocked(useRecentRequests).mockReturnValue({
      data: {
        requests: [makeRequest()],
        total: 1,
        limit: 20,
        offset: 0,
      },
      isLoading: false,
      error: null,
    } as ReturnType<typeof useRecentRequests>);

    const { container } = render(<RecentRequests />);

    // The table is wrapped in DragScrollArea, which drives horizontal scrolling
    // from pointer events (touch-action: pan-y) so mobile swipes track the finger
    // 1:1 instead of stalling on the browser's touch axis-lock (the "each swipe
    // only moves a bit" symptom). Guard the key classes against silent removal.
    const scrollWrapper = container.querySelector('table')?.parentElement;
    expect(scrollWrapper).toHaveClass('overflow-x-auto', 'overscroll-x-contain', 'touch-pan-y');
  });

  it('marks a total that stops at how far the list reaches back', async () => {
    const { useRecentRequests } = await import('@/lib/hooks');
    vi.mocked(useRecentRequests).mockReturnValue({
      data: {
        requests: [makeRequest()],
        total: 10000,
        total_capped: true,
        limit: 20,
        offset: 0,
      },
      isLoading: false,
      error: null,
    } as ReturnType<typeof useRecentRequests>);

    render(<RecentRequests />);

    expect(screen.getByText('10,000+ total requests')).toBeInTheDocument();
    // Its pages stay within the requests listed: 10,000 at 20 a page.
    expect(screen.getByText('Page 1 of 500')).toBeInTheDocument();
  });

  it('shows an exact total as it is', async () => {
    const { useRecentRequests } = await import('@/lib/hooks');
    vi.mocked(useRecentRequests).mockReturnValue({
      data: { requests: [makeRequest()], total: 1, limit: 20, offset: 0 },
      isLoading: false,
      error: null,
    } as ReturnType<typeof useRecentRequests>);

    render(<RecentRequests />);

    expect(screen.getByText('1 total request')).toBeInTheDocument();
  });

  it('rounds sub-second latencies consistently across metrics', async () => {
    const { useRecentRequests } = await import('@/lib/hooks');
    vi.mocked(useRecentRequests).mockReturnValue({
      data: {
        requests: [
          makeRequest({
            latency_ms: 456.7,
            ttft_ms: 123.4,
          }),
        ],
        total: 1,
        limit: 20,
        offset: 0,
      },
      isLoading: false,
      error: null,
    } as ReturnType<typeof useRecentRequests>);

    render(<RecentRequests />);

    fireEvent.click(screen.getAllByText('claude-sonnet')[0]);

    expect(screen.getByText('457ms')).toBeInTheDocument();
    expect(screen.getByText('123ms')).toBeInTheDocument();
  });
});

describe('RecentRequests with several keys', () => {
  const keys = [
    { key_prefix: 'hyi-laptop00', key_masked: 'hyi-lapt****', name: 'laptop' },
    { key_prefix: 'hyi-ci000000', key_masked: 'hyi-ci00****', name: null },
  ];

  async function mockPage(requests: RecentRequestItem[]) {
    const { useApiKeys, useRecentRequests } = await import('@/lib/hooks');
    vi.mocked(useApiKeys).mockReturnValue({ data: { keys } } as unknown as ReturnType<
      typeof useApiKeys
    >);
    vi.mocked(useRecentRequests).mockReturnValue({
      data: { requests, total: requests.length, limit: 20, offset: 0 },
      isLoading: false,
      error: null,
    } as ReturnType<typeof useRecentRequests>);
    return useRecentRequests;
  }

  it('names the key a request was made with in its details', async () => {
    await mockPage([makeRequest({ key_prefix: 'hyi-laptop00' })]);
    render(<RecentRequests />);

    fireEvent.click(screen.getAllByText('claude-sonnet')[0]);

    expect(screen.getByText('API Key')).toBeInTheDocument();
    expect(screen.getByText('laptop')).toBeInTheDocument();
    expect(screen.getByText('hyi-lapt****')).toBeInTheDocument();
  });

  it('filters the list to the key picked', async () => {
    const useRecentRequests = await mockPage([makeRequest()]);
    render(<RecentRequests />);

    fireEvent.click(screen.getByRole('combobox', { name: 'Filter by API key' }));
    fireEvent.click(screen.getByRole('option', { name: 'hyi-ci00****' }));

    expect(vi.mocked(useRecentRequests)).toHaveBeenLastCalledWith(20, 0, undefined, 'hyi-ci000000');
  });
  it('resets the filter and pagination when the selected key is removed', async () => {
    const useRecentRequests = await mockPage([makeRequest()]);
    const { useApiKeys } = await import('@/lib/hooks');
    vi.mocked(useRecentRequests).mockReturnValue({
      data: { requests: [makeRequest()], total: 40, limit: 20, offset: 0 },
      isLoading: false,
      error: null,
    } as ReturnType<typeof useRecentRequests>);
    const { rerender } = render(<RecentRequests />);
    fireEvent.click(screen.getByRole('combobox', { name: 'Filter by API key' }));
    fireEvent.click(screen.getByRole('option', { name: 'hyi-ci00****' }));
    fireEvent.click(screen.getByRole('button', { name: /Next/ }));
    expect(useRecentRequests).toHaveBeenLastCalledWith(20, 20, undefined, 'hyi-ci000000');
    vi.mocked(useApiKeys).mockReturnValue({ data: { keys: [keys[0]] } } as unknown as ReturnType<
      typeof useApiKeys
    >);
    vi.mocked(useRecentRequests).mockClear();
    rerender(<RecentRequests />);
    await waitFor(() =>
      expect(useRecentRequests).toHaveBeenLastCalledWith(20, 0, undefined, undefined),
    );
    // Even the first render after removal must not request the deleted prefix.
    expect(vi.mocked(useRecentRequests).mock.calls.every((call) => call[3] === undefined)).toBe(
      true,
    );
    expect(screen.queryByRole('combobox', { name: 'Filter by API key' })).not.toBeInTheDocument();
  });
});

describe('RecentRequests model-queued answers', () => {
  it('shows a model-queued 503 as a wait, and any other 503 as an error', async () => {
    // The user's error text is scrubbed of the class name; the flag says it.
    const { useRecentRequests } = await import('@/lib/hooks');
    vi.mocked(useRecentRequests).mockReturnValue({
      data: {
        requests: [
          makeRequest({
            request_id: 'req_queued',
            model_id: 'queued-model',
            status_code: 503,
            error: 'The model is waiting for a GPU. Retry shortly.',
            model_queued: true,
          }),
          makeRequest({
            request_id: 'req_failed',
            model_id: 'failed-model',
            status_code: 503,
            error: 'Service unavailable',
          }),
        ],
        total: 2,
        limit: 20,
        offset: 0,
      },
      isLoading: false,
      error: null,
    } as ReturnType<typeof useRecentRequests>);

    render(<RecentRequests />);

    const queued = screen.getByText('503 · queued');
    expect(queued.className).toContain('violet');
    expect(queued.className).not.toContain('red');
    expect(screen.getByText('503').className).toContain('red');

    const queuedLine = screen.getByTitle('The model is waiting for a GPU. Retry shortly.');
    expect(queuedLine.className).toContain('violet');
    expect(screen.getByTitle('Service unavailable').className).toContain('red');

    fireEvent.click(screen.getByText('queued-model'));
    expect(screen.getByText('Model queued')).toBeInTheDocument();
    expect(screen.queryByText('Request Error')).not.toBeInTheDocument();
  });
});
