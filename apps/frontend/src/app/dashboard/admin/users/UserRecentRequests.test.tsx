// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { AdminRecentRequestItem, AdminRecentRequestsResponse } from '@/lib/api/admin';
import { UserRecentRequests } from './UserRecentRequests';

vi.mock('react-hot-toast', () => ({
  default: { error: vi.fn(), success: vi.fn() },
}));

vi.mock('@/lib/api/admin', () => ({
  listRecentRequests: vi.fn(),
  getRecentRequestContent: vi.fn(),
}));

import { getRecentRequestContent, listRecentRequests } from '@/lib/api/admin';

function makeRequest(index: number): AdminRecentRequestItem {
  return {
    request_id: `req_${index}`,
    user_id: 'user_1',
    user_name: 'Ada',
    user_email: 'ada@example.com',
    model_id: 'gpt-4o-mini',
    provider: 'openai',
    timestamp: '2026-06-30T12:00:00.000Z',
    status_code: 200,
    latency_ms: 1200,
    prompt_tokens: 100,
    completion_tokens: 50,
    batch_job_id: null,
  };
}

function mockPage(page: Partial<AdminRecentRequestsResponse>) {
  vi.mocked(listRecentRequests).mockResolvedValue({
    requests: Array.from({ length: 25 }, (_, i) => makeRequest(i)),
    total: 25,
    limit: 25,
    offset: 0,
    total_exact: true,
    has_more: false,
    ...page,
  });
}

describe('UserRecentRequests paging', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  afterEach(cleanup);

  it('shows a total the backend could not finish counting as a lower bound', async () => {
    mockPage({ total: 25, total_exact: false, has_more: true });

    render(<UserRecentRequests userId="user_1" />);

    expect(await screen.findByText('25+ total')).toBeInTheDocument();
    // No "of N": the total is only the rows loaded so far.
    expect(screen.getByText(/^1\D25$/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Next' })).toBeEnabled();
  });

  it('stops at the page where has_more runs out', async () => {
    mockPage({ total: 40, total_exact: true, has_more: true });

    render(<UserRecentRequests userId="user_1" />);

    expect(await screen.findByText('40 total')).toBeInTheDocument();
    mockPage({
      requests: Array.from({ length: 15 }, (_, i) => makeRequest(25 + i)),
      total: 40,
      total_exact: true,
      has_more: false,
      offset: 25,
    });
    fireEvent.click(screen.getByRole('button', { name: 'Next' }));
    await screen.findByText(/^26\D40 of 40$/);
    expect(screen.getByRole('button', { name: 'Next' })).toBeDisabled();
  });

  it("asks for the account's requests by its exact id, not the search", async () => {
    mockPage({ total: 3, has_more: false });

    render(<UserRecentRequests userId="user_1" />);

    await screen.findByText('3 total');
    const call = vi.mocked(listRecentRequests).mock.calls.at(-1);
    // The search (3rd argument) matched any id, name or email containing it,
    // reading every account's requests of the week; accountId is the 12th.
    expect(call?.[2]).toBeUndefined();
    expect(call?.[11]).toBe('user_1');
  });

  it('asks for a fresh total on Refresh only', async () => {
    mockPage({ total: 3, has_more: false });

    render(<UserRecentRequests userId="user_1" />);

    await screen.findByText('3 total');
    // refresh is the 9th positional argument of listRecentRequests.
    expect(vi.mocked(listRecentRequests).mock.calls.at(-1)?.[8]).toBe(false);

    fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
    await waitFor(() => expect(vi.mocked(listRecentRequests).mock.calls.at(-1)?.[8]).toBe(true));
  });
});

describe('UserRecentRequests cache hit tokens', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  afterEach(cleanup);

  it("shows each request's cache hit tokens, a miss, and a count never reported", async () => {
    mockPage({
      requests: [
        { ...makeRequest(0), prompt_tokens: 1200, cache_read_tokens: 1000 },
        { ...makeRequest(1), prompt_tokens: 300, cache_read_tokens: 0 },
        { ...makeRequest(2), prompt_tokens: 80, cache_read_tokens: null },
        {
          ...makeRequest(3),
          prompt_tokens: null,
          completion_tokens: null,
          cache_read_tokens: null,
          status_code: 500,
        },
      ],
      total: 4,
      has_more: false,
    });

    render(<UserRecentRequests userId="user_1" />);

    expect(await screen.findByText('Cache hit')).toBeInTheDocument();
    const hit = screen.getByTitle('1,000 of 1,200 input tokens read from the prompt cache');
    expect(hit).toHaveTextContent('1,000');
    expect(hit).toHaveTextContent('83%');
    // A measured miss reads 0, not a dash.
    const miss = screen.getByTitle('0 of 300 input tokens read from the prompt cache');
    expect(miss).toHaveTextContent('0');
    expect(miss).toHaveTextContent('0%');
    // Not a miss: the provider did not say.
    expect(screen.getByTitle('The provider reported no cache count')).toHaveTextContent('—');
    // A failed request with no tokens at all: a bare dash.
    const rows = screen.getAllByRole('row');
    expect(rows).toHaveLength(5);
    const failedCacheCell = rows[4].querySelectorAll('td')[4];
    expect(failedCacheCell).toHaveTextContent('—');
    expect(failedCacheCell).not.toHaveAttribute('title');
  });
});

describe('UserRecentRequests model-queued answers', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  afterEach(cleanup);

  it('shows a model-queued 503 as a wait, and any other 503 as an error', async () => {
    // An on-demand model waiting for a GPU answers 503 "model queued": nothing
    // ran, and a batch retries it without spending an attempt.
    vi.mocked(getRecentRequestContent).mockResolvedValue({
      prompt: null,
      response: null,
      reasoning_content: null,
    });
    mockPage({
      requests: [
        {
          ...makeRequest(0),
          status_code: 503,
          error: "UpstreamModelQueued: 503, message='Service Unavailable'",
        },
        {
          ...makeRequest(1),
          status_code: 503,
          error: "ClientResponseError: 503, message='Service Unavailable'",
        },
      ],
      total: 2,
      has_more: false,
    });

    render(<UserRecentRequests userId="user_1" />);

    const queued = await screen.findByTitle(/^Model queued for capacity/);
    expect(queued).toHaveTextContent('503 · queued');
    expect(queued.className).toContain('violet');
    expect(queued.className).not.toContain('red');
    expect(screen.getByText('503').className).toContain('red');

    const queuedLine = screen.getByTitle(/^UpstreamModelQueued:/);
    expect(queuedLine.className).toContain('violet');
    expect(queuedLine.className).not.toContain('red');
    expect(screen.getByTitle(/^ClientResponseError: 503/).className).toContain('red');

    fireEvent.click(queuedLine);
    expect(
      await screen.findByText(/Model queued \(waiting for capacity, not a failure\)/),
    ).toBeInTheDocument();
    expect(screen.queryByText(/^Error: UpstreamModelQueued/)).not.toBeInTheDocument();
  });
});
