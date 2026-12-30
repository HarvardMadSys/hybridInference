import '@testing-library/jest-dom/vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import type { RecentRequestItem } from '@/lib/api/user';
import { LocaleProvider } from '@/components/providers/LocaleProvider';
import catalog from '@/lib/i18n/messages/zh-CN.json';
import { plainHttpClipboard, secureClipboard } from '@/test-utils/clipboard';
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
  it('shows RouteWise decision metadata in the detail panel', async () => {
    const { useRecentRequests } = await import('@/lib/hooks');
    vi.mocked(useRecentRequests).mockReturnValue({
      data: {
        requests: [
          makeRequest({
            routewise: { selected_provider_type: 'on_demand', backup_won: true },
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
    expect(screen.getByText('on_demand: anthropic; backup won')).toBeInTheDocument();
  });

  it('opens and closes a row with its details button, once per click', async () => {
    const { useRecentRequests } = await import('@/lib/hooks');
    vi.mocked(useRecentRequests).mockReturnValue({
      data: { requests: [makeRequest()], total: 1, limit: 20, offset: 0 },
      isLoading: false,
      error: null,
    } as ReturnType<typeof useRecentRequests>);

    render(<RecentRequests />);

    // A native button: Tab reaches it, and Enter or Space clicks it.
    const toggle = screen.getByRole('button', { name: /^Show details of claude-sonnet, .*2026/ });
    expect(toggle.tagName).toBe('BUTTON');
    toggle.focus();
    expect(toggle).toHaveFocus();
    expect(toggle).toHaveAttribute('aria-expanded', 'false');
    expect(toggle).not.toHaveAttribute('aria-controls');

    // One click, one toggle: the row it sits in must not toggle back.
    fireEvent.click(toggle);
    const details = screen.getByText('Request Details').closest('tr');
    expect(toggle).toHaveAttribute('aria-expanded', 'true');
    expect(toggle).toHaveAttribute('aria-controls', details?.id);
    expect(toggle).toHaveAccessibleName(/^Hide details of claude-sonnet, /);
    expect(toggle).toHaveFocus();

    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute('aria-expanded', 'false');
    expect(screen.queryByText('Request Details')).not.toBeInTheDocument();

    // A click anywhere else on the row still toggles it, and the button follows.
    fireEvent.click(screen.getByText('claude-sonnet'));
    expect(toggle).toHaveAttribute('aria-expanded', 'true');
    fireEvent.click(screen.getAllByText('claude-sonnet')[0]);
    expect(toggle).toHaveAttribute('aria-expanded', 'false');
  });

  it('says in Chinese that a request ID was copied', async () => {
    const { useRecentRequests } = await import('@/lib/hooks');
    vi.mocked(useRecentRequests).mockReturnValue({
      data: { requests: [makeRequest()], total: 1, limit: 20, offset: 0 },
      isLoading: false,
      error: null,
    } as ReturnType<typeof useRecentRequests>);
    secureClipboard(async () => {});
    render(
      <LocaleProvider locale="zh-CN" catalog={catalog} moduleLocale="">
        <RecentRequests />
      </LocaleProvider>,
    );

    fireEvent.click(screen.getAllByText('claude-sonnet')[0]);
    fireEvent.click(screen.getByRole('button', { name: '复制请求 ID' }));

    expect(await screen.findByRole('button', { name: '已复制' })).toBeInTheDocument();
  });

  it('copies a request ID on a plain-http console', async () => {
    const { useRecentRequests } = await import('@/lib/hooks');
    const request = makeRequest();
    vi.mocked(useRecentRequests).mockReturnValue({
      data: { requests: [request], total: 1, limit: 20, offset: 0 },
      isLoading: false,
      error: null,
    } as ReturnType<typeof useRecentRequests>);
    const copied = plainHttpClipboard();
    render(<RecentRequests />);

    fireEvent.click(screen.getAllByText('claude-sonnet')[0]);
    fireEvent.click(screen.getByRole('button', { name: 'Copy request ID' }));

    expect(await screen.findByRole('button', { name: 'Copied' })).toBeInTheDocument();
    expect(copied.text).toBe(request.request_id);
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

    expect(vi.mocked(useRecentRequests)).toHaveBeenLastCalledWith(20, 0, 'hyi-ci000000');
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
    expect(useRecentRequests).toHaveBeenLastCalledWith(20, 20, 'hyi-ci000000');
    vi.mocked(useApiKeys).mockReturnValue({ data: { keys: [keys[0]] } } as unknown as ReturnType<
      typeof useApiKeys
    >);
    vi.mocked(useRecentRequests).mockClear();
    rerender(<RecentRequests />);
    await waitFor(() => expect(useRecentRequests).toHaveBeenLastCalledWith(20, 0, undefined));
    // Even the first render after removal must not request the deleted prefix.
    expect(vi.mocked(useRecentRequests).mock.calls.every((call) => call[2] === undefined)).toBe(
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
