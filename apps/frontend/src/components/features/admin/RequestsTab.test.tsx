import '@testing-library/jest-dom/vitest';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { AdminRecentRequestItem, AdminRecentRequestsResponse } from '@/lib/api/admin';
import { formatRequestWindow, RequestsTab } from './RequestsTab';

vi.mock('react-hot-toast', () => ({
  default: { error: vi.fn(), success: vi.fn() },
}));

vi.mock('@/lib/api/admin', () => ({
  listRecentRequests: vi.fn(),
  getRequestMetrics: vi.fn(),
  getRecentRequestContent: vi.fn(),
  getRecentRequestsPerformance: vi.fn(),
  getRecentRequestOffloads: vi.fn(),
  clearErrorRequests: vi.fn(),
  exportRequests: vi.fn(),
}));

import {
  clearErrorRequests,
  exportRequests,
  getRecentRequestContent,
  getRecentRequestOffloads,
  getRecentRequestsPerformance,
  getRequestMetrics,
  listRecentRequests,
} from '@/lib/api/admin';
import { chooseOption, openOptions, optionLabels } from '@/test-utils/select';
import { SiteConfigProvider } from '@/components/providers/SiteConfigProvider';
import { buildTimeSiteConfig } from '@/config/site-config';

function makeRequest(overrides: Partial<AdminRecentRequestItem> = {}): AdminRecentRequestItem {
  return {
    request_id: 'req_abc123',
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
    ...overrides,
  };
}

type PointerCaptureProto = {
  setPointerCapture: (pointerId: number) => void;
  hasPointerCapture: (pointerId: number) => boolean;
  releasePointerCapture: (pointerId: number) => void;
};

function getScrollContainer(): HTMLElement {
  const el = document.querySelector<HTMLElement>('[aria-label="Recent requests table"]');
  if (!el) throw new Error('request table scroll container not found');
  return el;
}

// jsdom performs no layout, so scrollWidth/clientWidth are both 0 and the
// drag-to-pan path in DragScrollArea no-ops. Force the container to
// report horizontal overflow so the pointer handlers actually engage.
function forceOverflow(el: HTMLElement): void {
  Object.defineProperty(el, 'scrollWidth', { configurable: true, value: 1000 });
  Object.defineProperty(el, 'clientWidth', { configurable: true, value: 200 });
}

describe('RequestsTab row expansion', () => {
  let setPointerCaptureSpy: ReturnType<typeof vi.fn>;
  let releasePointerCaptureSpy: ReturnType<typeof vi.fn>;

  // jsdom does not implement the Pointer Capture API. Stash whatever is there
  // (usually nothing) so we can restore it in afterEach and not leak our
  // stand-ins onto Element.prototype for other test files.
  const protoOriginal = Element.prototype as unknown as Partial<PointerCaptureProto>;
  const original = {
    setPointerCapture: protoOriginal.setPointerCapture,
    hasPointerCapture: protoOriginal.hasPointerCapture,
    releasePointerCapture: protoOriginal.releasePointerCapture,
  };

  beforeEach(() => {
    vi.clearAllMocks();

    // Track captured pointer ids so hasPointerCapture/releasePointerCapture
    // behave realistically — this exercises the component's release path on
    // drag end rather than stubbing it out.
    const captured = new Set<number>();
    setPointerCaptureSpy = vi.fn((pointerId: number) => {
      captured.add(pointerId);
    });
    releasePointerCaptureSpy = vi.fn((pointerId: number) => {
      captured.delete(pointerId);
    });
    const proto = Element.prototype as unknown as PointerCaptureProto;
    proto.setPointerCapture =
      setPointerCaptureSpy as unknown as PointerCaptureProto['setPointerCapture'];
    proto.hasPointerCapture = ((pointerId: number) =>
      captured.has(pointerId)) as PointerCaptureProto['hasPointerCapture'];
    proto.releasePointerCapture =
      releasePointerCaptureSpy as unknown as PointerCaptureProto['releasePointerCapture'];

    vi.mocked(getRequestMetrics).mockResolvedValue({
      generated_at: '2026-06-30T12:00:00.000Z',
      windows: [],
      source: 'interactive' as const,
    });
    vi.mocked(getRecentRequestContent).mockResolvedValue({
      prompt: 'hello world',
      response: 'hi there',
      reasoning_content: null,
    });
    vi.mocked(listRecentRequests).mockResolvedValue({
      requests: [makeRequest()],
      total: 1,
      limit: 50,
      offset: 0,
      total_exact: true,
      has_more: false,
    });
    vi.mocked(getRecentRequestsPerformance).mockResolvedValue({
      generated_at: '2026-06-30T12:00:00.000Z',
      days: 1,
      groups: [],
      truncated: false,
    });
    vi.mocked(getRecentRequestOffloads).mockResolvedValue({
      generated_at: '2026-06-30T12:00:00.000Z',
      days: 1,
      total_offloaded: 0,
      groups: [],
      truncated: false,
    });
  });

  afterEach(() => {
    cleanup();
    const proto = Element.prototype as unknown as Partial<PointerCaptureProto>;
    if (original.setPointerCapture) {
      proto.setPointerCapture = original.setPointerCapture;
    } else {
      delete proto.setPointerCapture;
    }
    if (original.hasPointerCapture) {
      proto.hasPointerCapture = original.hasPointerCapture;
    } else {
      delete proto.hasPointerCapture;
    }
    if (original.releasePointerCapture) {
      proto.releasePointerCapture = original.releasePointerCapture;
    } else {
      delete proto.releasePointerCapture;
    }
  });

  it('expands a row on a plain click without capturing the pointer', async () => {
    render(<RequestsTab />);

    const cell = await screen.findByText('gpt-4o-mini');
    forceOverflow(getScrollContainer());

    expect(screen.queryByText('Request ID:')).not.toBeInTheDocument();

    // A real mouse click is pointerdown -> pointerup -> click with no movement.
    fireEvent.pointerDown(cell, { button: 0, pointerId: 1, pointerType: 'mouse', clientX: 40 });
    fireEvent.pointerUp(cell, { pointerId: 1, pointerType: 'mouse', clientX: 40 });
    fireEvent.click(cell);

    // The detail panel opens and the prompt/response content lazy-loads.
    expect(screen.getByText('Request ID:')).toBeInTheDocument();
    expect(await screen.findByText('Prompt:')).toBeInTheDocument();
    expect(getRecentRequestContent).toHaveBeenCalledWith('req_abc123');

    // Regression guard for PR #826: capturing the pointer on pointerdown
    // retargets the trailing click to the scroll container, so the row's
    // onClick never fires and clicking a request stops showing its details.
    expect(setPointerCaptureSpy).not.toHaveBeenCalled();
    expect(releasePointerCaptureSpy).not.toHaveBeenCalled();
  });

  it('loads the content again when a row whose load failed is opened again', async () => {
    vi.mocked(getRecentRequestContent).mockRejectedValueOnce(new Error('gateway away'));
    render(<RequestsTab />);

    const cell = await screen.findByText('gpt-4o-mini');
    fireEvent.click(cell);
    expect(await screen.findByText(/Failed to load content: gateway away/)).toBeInTheDocument();
    fireEvent.click(cell);
    fireEvent.click(cell);
    expect(await screen.findByText('Prompt:')).toBeInTheDocument();
    expect(getRecentRequestContent).toHaveBeenCalledTimes(2);

    // What loaded is kept.
    fireEvent.click(cell);
    fireEvent.click(cell);
    expect(screen.getByText('Prompt:')).toBeInTheDocument();
    expect(getRecentRequestContent).toHaveBeenCalledTimes(2);
  });

  it('pans on mouse drag and swallows the trailing click instead of expanding', async () => {
    render(<RequestsTab />);

    const cell = await screen.findByText('gpt-4o-mini');
    forceOverflow(getScrollContainer());

    fireEvent.pointerDown(cell, { button: 0, pointerId: 1, pointerType: 'mouse', clientX: 40 });
    // Move well past the slop threshold: this is unambiguously a drag, not a tap.
    fireEvent.pointerMove(cell, { pointerId: 1, pointerType: 'mouse', clientX: 140 });
    fireEvent.pointerUp(cell, { pointerId: 1, pointerType: 'mouse', clientX: 140 });
    fireEvent.click(cell);

    // A real drag captures the pointer (so panning keeps tracking even if it
    // leaves the table) and suppresses the click, so no row expands.
    expect(setPointerCaptureSpy).toHaveBeenCalledTimes(1);
    // The capture is released when the drag ends (endDrag's hasPointerCapture
    // guard sees the still-captured pointer).
    expect(releasePointerCaptureSpy).toHaveBeenCalledTimes(1);
    expect(screen.queryByText('Request ID:')).not.toBeInTheDocument();
    expect(getRecentRequestContent).not.toHaveBeenCalled();
  });

  it("links a row's user to that account on the Users tab, without expanding the row", async () => {
    render(<RequestsTab />);

    const link = await screen.findByRole('link', { name: /Ada/ });
    expect(link).toHaveAttribute('href', '/dashboard/admin/users?q=user_1&open=user_1');
    expect(link).toHaveTextContent('ada@example.com');

    // Nothing here stops the browser from following the link.
    expect(fireEvent.click(link)).toBe(true);

    // Going to the account neither opens the request nor narrows this list.
    expect(screen.queryByText('Request ID:')).not.toBeInTheDocument();
    expect(getRecentRequestContent).not.toHaveBeenCalled();
    expect(screen.getByRole('textbox', { name: 'Search user ID, name, or email…' })).toHaveValue(
      '',
    );
    expect(listRecentRequests).toHaveBeenCalledTimes(1);
  });

  it('loads the per-endpoint performance panel with the tab filters', async () => {
    render(<RequestsTab />);

    await screen.findByText('gpt-4o-mini');
    expect(getRecentRequestsPerformance).toHaveBeenCalledWith({
      // The panel's own window, not the tab's 7d default.
      hours: 1,
      userId: undefined,
      modelId: undefined,
      requestType: undefined,
      // The rows the table lists: Recent Requests leaves the batch worker's out.
      source: 'interactive',
      refresh: false,
    });

    // The lookback re-scopes the list but not the summary: TTFT and decode
    // throughput are read over the panel's own hour whatever the tab shows.
    chooseOption('Lookback window', '30d');
    await waitFor(() =>
      // days is the 7th positional argument of listRecentRequests.
      expect(vi.mocked(listRecentRequests).mock.calls.at(-1)?.[6]).toBe(30),
    );
    expect(getRecentRequestsPerformance).toHaveBeenCalledTimes(1);

    // Refresh reloads the summary and asks the backend for fresh numbers.
    fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
    await waitFor(() =>
      expect(getRecentRequestsPerformance).toHaveBeenLastCalledWith(
        expect.objectContaining({ hours: 1, refresh: true }),
      ),
    );
  });

  it('leaves touch gestures to native scrolling (no JS pan / pointer capture)', async () => {
    render(<RequestsTab />);

    const cell = await screen.findByText('gpt-4o-mini');
    forceOverflow(getScrollContainer());

    // A touch drag must NOT be hijacked by the JS pan handler — touch relies on
    // the browser's native horizontal scrolling so it keeps inertial momentum.
    fireEvent.pointerDown(cell, { button: 0, pointerId: 2, pointerType: 'touch', clientX: 40 });
    fireEvent.pointerMove(cell, { pointerId: 2, pointerType: 'touch', clientX: 140 });
    fireEvent.pointerUp(cell, { pointerId: 2, pointerType: 'touch', clientX: 140 });

    expect(setPointerCaptureSpy).not.toHaveBeenCalled();
  });

  it('scrolls with the arrow keys, and from the scrollbar above the table', async () => {
    render(<RequestsTab />);

    await screen.findByText('gpt-4o-mini');
    const table = getScrollContainer();
    forceOverflow(table);
    // Nothing is laid out here, so have the width read again.
    fireEvent(window, new Event('resize'));

    fireEvent.keyDown(table, { key: 'ArrowRight' });
    expect(table.scrollLeft).toBe(100);

    const above = screen.getByLabelText('Scroll request columns horizontally');
    above.scrollLeft = 300;
    fireEvent.scroll(above);
    expect(table.scrollLeft).toBe(300);
  });
});

describe('RequestsTab session labelling', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(getRequestMetrics).mockResolvedValue({
      generated_at: '2026-06-30T12:00:00.000Z',
      windows: [],
      source: 'interactive' as const,
    });
    vi.mocked(getRecentRequestContent).mockResolvedValue({
      prompt: 'hello world',
      response: 'hi there',
      reasoning_content: null,
    });
    vi.mocked(getRecentRequestsPerformance).mockResolvedValue({
      generated_at: '2026-06-30T12:00:00.000Z',
      days: 1,
      groups: [],
      truncated: false,
    });
    vi.mocked(getRecentRequestOffloads).mockResolvedValue({
      generated_at: '2026-06-30T12:00:00.000Z',
      days: 1,
      total_offloaded: 0,
      groups: [],
      truncated: false,
    });
    vi.mocked(listRecentRequests).mockResolvedValue({
      requests: [
        makeRequest({
          session_id: '7c6b5a49-3827-1605-f4e3-d2c1b0a99887',
          session_id_source: 'metadata.user_id',
        }),
      ],
      total: 1,
      limit: 50,
      offset: 0,
      total_exact: true,
      has_more: false,
    });
  });

  afterEach(cleanup);

  it('deletes the last hour of errors only after a confirmation, once', async () => {
    vi.mocked(clearErrorRequests).mockResolvedValue({
      message: 'Deleted 3 error requests.',
    } as never);
    render(<RequestsTab />);

    fireEvent.click(await screen.findByRole('button', { name: 'Clear errors…' }));
    let dialog = screen.getByRole('dialog', { name: 'Delete error requests?' });
    expect(dialog).toHaveTextContent('cannot be undone');
    // The narrower span is the one chosen until the administrator picks another.
    expect(within(dialog).getByRole('radio', { name: 'The past hour' })).toBeChecked();
    fireEvent.click(within(dialog).getByRole('button', { name: 'Cancel' }));
    expect(clearErrorRequests).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole('button', { name: 'Clear errors…' }));
    dialog = screen.getByRole('dialog');
    fireEvent.click(within(dialog).getByRole('button', { name: 'Delete error requests' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(clearErrorRequests).toHaveBeenCalledTimes(1);
    // Only the errors this tab lists: the batch worker's rows are kept.
    expect(clearErrorRequests).toHaveBeenCalledWith(1, 'interactive');
  });

  it("withdraws the rows of the filters before when the new filters' read fails", async () => {
    render(<RequestsTab />);
    await screen.findByRole('link', { name: /Ada/ });
    vi.mocked(listRecentRequests).mockRejectedValueOnce(new Error('read timeout'));
    chooseOption('Filter by outcome', 'Errors');

    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent('The requests could not be loaded: read timeout');
    expect(screen.queryByRole('link', { name: /Ada/ })).toBeNull();
    expect(screen.queryByText('No requests found')).toBeNull();
    expect(screen.queryByText(/ entries$/)).toBeNull();

    fireEvent.click(within(alert).getByRole('button', { name: 'Retry' }));
    expect(await screen.findByRole('link', { name: /Ada/ })).toBeInTheDocument();
    expect(screen.queryByRole('alert')).toBeNull();

    // The rows of the same filters stay when a Refresh of them fails.
    vi.mocked(listRecentRequests).mockRejectedValueOnce(new Error('read timeout'));
    fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
    expect(await screen.findByRole('alert')).toBeInTheDocument();
    expect(screen.getByRole('link', { name: /Ada/ })).toBeInTheDocument();
  });

  it('deletes the past day of errors when that span is chosen', async () => {
    vi.mocked(clearErrorRequests).mockResolvedValue({
      message: 'Deleted 12 error requests.',
    } as never);
    render(<RequestsTab />);

    fireEvent.click(await screen.findByRole('button', { name: 'Clear errors…' }));
    let dialog = screen.getByRole('dialog', { name: 'Delete error requests?' });
    fireEvent.click(within(dialog).getByRole('radio', { name: 'The past day (24 hours)' }));
    expect(within(dialog).getByRole('radio', { name: 'The past day (24 hours)' })).toBeChecked();
    // A choice made and then cancelled is not kept for the next confirmation.
    fireEvent.click(within(dialog).getByRole('button', { name: 'Cancel' }));
    fireEvent.click(screen.getByRole('button', { name: 'Clear errors…' }));
    dialog = screen.getByRole('dialog');
    expect(within(dialog).getByRole('radio', { name: 'The past hour' })).toBeChecked();

    fireEvent.click(within(dialog).getByRole('radio', { name: 'The past day (24 hours)' }));
    fireEvent.click(within(dialog).getByRole('button', { name: 'Delete error requests' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(clearErrorRequests).toHaveBeenCalledTimes(1);
    expect(clearErrorRequests).toHaveBeenCalledWith(24, 'interactive');
  });

  it('says that the deletion ignores the filters on the list', async () => {
    render(<RequestsTab />);
    const warning = /filters don't apply/;

    fireEvent.click(await screen.findByRole('button', { name: 'Clear errors…' }));
    let dialog = screen.getByRole('dialog');
    expect(dialog).toHaveTextContent("Every user's requests that ended in an error");
    expect(dialog).not.toHaveTextContent('listed here');
    expect(dialog).not.toHaveTextContent(warning);
    fireEvent.click(within(dialog).getByRole('button', { name: 'Cancel' }));

    fireEvent.change(screen.getByPlaceholderText('Filter by model…'), {
      target: { value: 'gemma' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Clear errors…' }));
    dialog = screen.getByRole('dialog');
    expect(dialog).toHaveTextContent(warning);
  });

  it('exports the whole of the end date', async () => {
    vi.mocked(exportRequests).mockResolvedValue(undefined);
    render(<RequestsTab />);

    fireEvent.click(await screen.findByRole('button', { name: 'Export JSONL' }));
    // The gateway reads the days in UTC, whatever the browser's zone.
    fireEvent.change(screen.getByLabelText('Start date (UTC)'), {
      target: { value: '2026-09-01' },
    });
    fireEvent.change(screen.getByLabelText('End date (UTC)'), { target: { value: '2026-09-02' } });
    fireEvent.click(screen.getByRole('button', { name: 'Export' }));

    // The log's timestamps have microseconds, and the gateway's end is inclusive.
    await waitFor(() =>
      expect(exportRequests).toHaveBeenCalledWith(
        expect.objectContaining({
          startTime: '2026-09-01T00:00:00.000Z',
          endTime: '2026-09-02T23:59:59.999999Z',
        }),
      ),
    );
  });

  it("shows a row's session, shortened, with the full value and its source in the title", async () => {
    render(<RequestsTab />);

    const chip = await screen.findByTitle(/^session 7c6b5a49-3827-1605-f4e3-d2c1b0a99887/);
    // A UUID is too long for a dense row; the head is enough to see that a run
    // of rows belongs to one conversation.
    expect(chip).toHaveTextContent('7c6b5a49…');
    // Where it came from matters: a session read out of a client's composite
    // user id is inferred, not declared.
    expect(chip).toHaveAttribute('title', expect.stringContaining('from metadata.user_id'));
  });

  it('filters the list to one session when its chip is clicked, and clears again', async () => {
    render(<RequestsTab />);

    fireEvent.click(await screen.findByTitle(/^session 7c6b5a49/));

    await waitFor(() =>
      // sessionId is the 8th positional argument of listRecentRequests.
      expect(vi.mocked(listRecentRequests).mock.calls.at(-1)?.[7]).toBe(
        '7c6b5a49-3827-1605-f4e3-d2c1b0a99887',
      ),
    );

    fireEvent.click(screen.getByRole('button', { name: 'Clear session filter' }));

    await waitFor(() =>
      expect(vi.mocked(listRecentRequests).mock.calls.at(-1)?.[7]).toBeUndefined(),
    );
  });

  it('exports the selected session rather than every session', async () => {
    vi.mocked(exportRequests).mockResolvedValue(undefined);
    render(<RequestsTab />);

    fireEvent.click(await screen.findByTitle(/^session 7c6b5a49/));
    fireEvent.click(screen.getByRole('button', { name: 'Export JSONL' }));
    fireEvent.change(screen.getByLabelText('Start date (UTC)'), {
      target: { value: '2026-09-01' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Export' }));

    await waitFor(() =>
      expect(exportRequests).toHaveBeenCalledWith(
        expect.objectContaining({ sessionId: '7c6b5a49-3827-1605-f4e3-d2c1b0a99887' }),
      ),
    );
  });

  it('shows the full session and its source in the expanded row', async () => {
    render(<RequestsTab />);

    fireEvent.click(await screen.findByText('gpt-4o-mini'));

    expect(screen.getByText('Session:')).toBeInTheDocument();
    expect(screen.getByText('7c6b5a49-3827-1605-f4e3-d2c1b0a99887')).toBeInTheDocument();
    expect(screen.getByText('(from metadata.user_id)')).toBeInTheDocument();
  });
});

describe('RequestsTab client disconnect classification', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(getRequestMetrics).mockResolvedValue({
      generated_at: '2026-06-30T12:00:00.000Z',
      windows: [
        {
          key: '1h',
          label: 'Last 1 hour',
          window_minutes: 60,
          bucket_minutes: 5,
          total_requests: 100,
          success_requests: 80,
          error_requests: 3,
          client_disconnect_requests: 17,
          avg_latency_ms: 950,
          buckets: [
            {
              start_time: '2026-06-30T11:55:00.000Z',
              request_count: 100,
              success_count: 80,
              error_count: 3,
              client_disconnect_count: 17,
              avg_latency_ms: 950,
              batch_request_count: 0,
              batch_error_count: 0,
            },
          ],
          batch_requests: 0,
          batch_error_requests: 0,
        },
      ],
      source: 'interactive' as const,
    });
    vi.mocked(getRecentRequestContent).mockResolvedValue({
      prompt: 'hello world',
      response: 'hi there',
      reasoning_content: null,
    });
    vi.mocked(getRecentRequestsPerformance).mockResolvedValue({
      generated_at: '2026-06-30T12:00:00.000Z',
      days: 1,
      groups: [],
      truncated: false,
    });
    vi.mocked(getRecentRequestOffloads).mockResolvedValue({
      generated_at: '2026-06-30T12:00:00.000Z',
      days: 1,
      total_offloaded: 0,
      groups: [],
      truncated: false,
    });
    vi.mocked(listRecentRequests).mockResolvedValue({
      requests: [
        makeRequest({
          request_id: 'req_disconnect',
          status_code: 499,
          terminal_state: 'client_disconnect',
        }),
        // Same status, no cancellation marker: an upstream answered 499, which
        // is a real failure the gateway only relayed.
        makeRequest({ request_id: 'req_upstream_499', status_code: 499 }),
      ],
      total: 2,
      limit: 50,
      offset: 0,
      total_exact: true,
      has_more: false,
    });
  });

  afterEach(cleanup);

  it('filters the list by outcome', async () => {
    render(<RequestsTab />);
    // Two rows share this model, so match all of them.
    await screen.findAllByText('gpt-4o-mini');

    // outcome is the 5th positional argument of listRecentRequests.
    expect(vi.mocked(listRecentRequests).mock.calls.at(-1)?.[4]).toBe('all');

    chooseOption('Filter by outcome', 'Client disconnects');
    await waitFor(() =>
      expect(vi.mocked(listRecentRequests).mock.calls.at(-1)?.[4]).toBe('client_disconnect'),
    );

    chooseOption('Filter by outcome', 'Errors, no disconnects');
    await waitFor(() =>
      expect(vi.mocked(listRecentRequests).mock.calls.at(-1)?.[4]).toBe(
        'errors_excluding_disconnects',
      ),
    );
  });

  it('carries the outcome filter into the JSONL export', async () => {
    render(<RequestsTab />);
    // Two rows share this model, so match all of them.
    await screen.findAllByText('gpt-4o-mini');

    chooseOption('Filter by outcome', 'Client disconnects');
    fireEvent.click(screen.getByRole('button', { name: 'Export JSONL' }));
    fireEvent.change(
      screen.getByLabelText(/Start date/i) ?? screen.getByLabelText('Start date (UTC)'),
      {
        target: { value: '2026-06-01' },
      },
    );
    fireEvent.click(screen.getByRole('button', { name: 'Export' }));

    await waitFor(() =>
      expect(exportRequests).toHaveBeenCalledWith(
        expect.objectContaining({ outcome: 'client_disconnect' }),
      ),
    );
  });

  it('leaves an upstream’s own 499 badged as the error it is', async () => {
    // Both failure handlers log whatever status the upstream exception carried,
    // so the status alone cannot say the caller hung up — only the gateway's
    // terminal_state can. Badging this amber would excuse a real failure.
    render(<RequestsTab />);

    await screen.findByTitle('Client disconnected before the stream completed');
    const badges = screen.getAllByText('499');
    expect(badges).toHaveLength(2);
    const unmarked = badges.filter((b) => !b.getAttribute('title'));
    expect(unmarked).toHaveLength(1);
    expect(unmarked[0].className).toContain('red');
    expect(unmarked[0].className).not.toContain('amber');
  });

  it('badges a model-queued 503 as a wait, and any other 503 as an error', async () => {
    // An on-demand model waiting for a GPU answers 503 "model queued": nothing
    // ran and the batch worker retries it with the attempt unspent. A batch
    // waiting an hour logged a red row per try and read as a failing batch.
    vi.mocked(listRecentRequests).mockResolvedValue({
      requests: [
        makeRequest({
          request_id: 'req_queued',
          status_code: 503,
          error:
            'UpstreamModelQueued: 503, message=\'Service Unavailable\' | upstream_body={"error": {}}',
        }),
        makeRequest({
          request_id: 'req_other_503',
          status_code: 503,
          error: "ClientResponseError: 503, message='Service Unavailable'",
        }),
      ],
      total: 2,
      limit: 50,
      offset: 0,
      total_exact: true,
      has_more: false,
    });
    render(<RequestsTab />);

    const queued = await screen.findByTitle(/^Model queued for capacity/);
    expect(queued).toHaveTextContent('503 · queued');
    expect(queued.className).toContain('violet');
    expect(queued.className).not.toContain('red');

    const other = screen.getByText('503');
    expect(other.className).toContain('red');
    expect(other.getAttribute('title')).toBeNull();

    // Nor is the error line under the model drawn as a failure.
    const queuedLine = screen.getByTitle(/^UpstreamModelQueued:/);
    expect(queuedLine.className).toContain('violet');
    expect(queuedLine.className).not.toContain('red');
    expect(screen.getByTitle(/^ClientResponseError: 503/).className).toContain('red');
  });
});

describe('RequestsTab credential state', () => {
  function mockList(requests: AdminRecentRequestItem[]): void {
    vi.mocked(getRequestMetrics).mockResolvedValue({
      generated_at: '2026-06-30T12:00:00.000Z',
      windows: [],
      source: 'interactive' as const,
    });
    vi.mocked(getRecentRequestsPerformance).mockResolvedValue({
      generated_at: '2026-06-30T12:00:00.000Z',
      days: 1,
      groups: [],
      truncated: false,
    });
    vi.mocked(getRecentRequestOffloads).mockResolvedValue({
      generated_at: '2026-06-30T12:00:00.000Z',
      days: 1,
      total_offloaded: 0,
      groups: [],
      truncated: false,
    });
    vi.mocked(listRecentRequests).mockResolvedValue({
      requests,
      total: requests.length,
      limit: 50,
      offset: 0,
      total_exact: true,
      has_more: false,
    });
  }

  beforeEach(() => {
    vi.clearAllMocks();
  });

  afterEach(cleanup);

  it('names the account behind a dead key, and labels the key', async () => {
    // What the auth-failure blocklist actually catches: a caller of the
    // deployment's own whose key was rotated away. The account is named from
    // credential_owner_id — it is not in user_id, because the gateway
    // identified this caller without authenticating them — and the label is
    // what stops the row reading as an ordinary request by that user.
    mockList([
      makeRequest({
        status_code: 429,
        error: 'ip_blocked',
        user_id: null,
        user_name: null,
        user_email: null,
        credential_state: 'revoked',
        credential_owner_id: 'user_1',
      }),
    ]);

    render(<RequestsTab />);

    expect(await screen.findByText('revoked key')).toBeInTheDocument();
    expect(screen.getAllByText('user_1').length).toBeGreaterThan(0);
    // Not presented as the account that made the request, whose name would link to it.
    expect(screen.queryByRole('link', { name: /user_1/ })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /user_1/ })).not.toBeInTheDocument();
  });

  it('reads a suspended owner as an account, not a key', async () => {
    mockList([
      makeRequest({
        status_code: 429,
        error: 'ip_blocked',
        user_id: null,
        user_name: null,
        user_email: null,
        credential_state: 'user_suspended',
        credential_owner_id: 'user_1',
      }),
    ]);

    render(<RequestsTab />);

    expect(await screen.findByText('suspended account')).toBeInTheDocument();
  });

  it('shows no label when the key presented was still live', async () => {
    // A live key refused for *where* it called from is collateral damage, not
    // a credential problem — nothing to tell the operator to go fix.
    mockList([makeRequest({ status_code: 429, error: 'ip_blocked', credential_state: 'active' })]);

    render(<RequestsTab />);

    await screen.findAllByText('Ada');
    expect(screen.queryByText('active key')).not.toBeInTheDocument();
  });
});

describe('RequestsTab total and paging', () => {
  function mockPage(page: Partial<AdminRecentRequestsResponse>) {
    vi.mocked(getRequestMetrics).mockResolvedValue({
      generated_at: '2026-06-30T12:00:00.000Z',
      windows: [],
      source: 'interactive' as const,
    });
    vi.mocked(getRecentRequestsPerformance).mockResolvedValue({
      generated_at: '2026-06-30T12:00:00.000Z',
      days: 1,
      groups: [],
      truncated: false,
    });
    vi.mocked(getRecentRequestOffloads).mockResolvedValue({
      generated_at: '2026-06-30T12:00:00.000Z',
      days: 1,
      total_offloaded: 0,
      groups: [],
      truncated: false,
    });
    vi.mocked(listRecentRequests).mockResolvedValue({
      requests: Array.from({ length: 50 }, (_, i) => makeRequest({ request_id: `req_${i}` })),
      total: 50,
      limit: 50,
      offset: 0,
      total_exact: true,
      has_more: false,
      ...page,
    });
  }

  beforeEach(() => {
    vi.clearAllMocks();
  });

  afterEach(cleanup);

  it('shows a total the backend could not finish counting as a lower bound', async () => {
    // The count ran past the backend's budget, so the total is only the rows
    // through this page. Paging follows has_more: a page count would be made up.
    mockPage({ total: 50, total_exact: false, has_more: true });

    render(<RequestsTab />);

    expect(await screen.findByText('50+ entries')).toBeInTheDocument();
    expect(screen.getByText('(page 1)')).toBeInTheDocument();
    expect(screen.queryByLabelText('Page number to jump to')).not.toBeInTheDocument();
    const pager = screen.getByText('Next').closest('div')!;
    const nextButton = within(pager).getByRole('button', { name: 'Next' });
    expect(nextButton).toBeEnabled();

    fireEvent.click(nextButton);
    await waitFor(() =>
      // offset is the 2nd positional argument of listRecentRequests.
      expect(vi.mocked(listRecentRequests).mock.calls.at(-1)?.[1]).toBe(50),
    );
  });

  it('pages by has_more, not by a total that trails rows logged since', async () => {
    // The backend reuses a total for a minute. By it, page 2 of 100 rows is the
    // last; the page itself, read just now, says there is more.
    mockPage({ total: 100, total_exact: true, has_more: true });

    render(<RequestsTab />);

    await screen.findByText('100 entries');
    const pager = screen.getByText('Next').closest('div')!;
    fireEvent.click(within(pager).getByRole('button', { name: 'Next' }));
    await waitFor(() => expect(vi.mocked(listRecentRequests).mock.calls.at(-1)?.[1]).toBe(50));
    await screen.findByText(/^51\D100 of 100$/);
    expect(within(pager).getByRole('button', { name: 'Next' })).toBeEnabled();

    // And the last page is where has_more runs out.
    mockPage({ total: 100, total_exact: true, has_more: false });
    fireEvent.click(within(pager).getByRole('button', { name: 'Next' }));
    await waitFor(() => expect(vi.mocked(listRecentRequests).mock.calls.at(-1)?.[1]).toBe(100));
    await waitFor(() => expect(within(pager).getByRole('button', { name: 'Next' })).toBeDisabled());
  });

  it.each([
    ['an exact total', { total: 20, total_exact: true }],
    ['a total not counted', { total: 50, total_exact: false }],
  ])('goes back to the last page when a reload finds this one gone, with %s', async (_, end) => {
    mockPage({ total: 100, has_more: true });
    render(<RequestsTab />);
    await screen.findByText('100 entries');
    fireEvent.click(screen.getByRole('button', { name: 'Next' }));
    await screen.findByText(/^51\D100 of 100$/);

    vi.mocked(listRecentRequests).mockImplementation(async (limit, offset) => ({
      requests: offset ? [] : [makeRequest({ request_id: 'left' })],
      limit: limit ?? 50,
      offset: offset ?? 0,
      has_more: false,
      ...end,
    }));
    fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
    await waitFor(() => expect(vi.mocked(listRecentRequests).mock.calls.at(-1)?.[1]).toBe(0));
    expect(await screen.findByText('Ada')).toBeVisible();
    expect(screen.queryByText('Prev')).toBeNull();
  });

  it('asks for a fresh total on Refresh, not on an ordinary load', async () => {
    mockPage({ total: 120, has_more: true });

    render(<RequestsTab />);

    await screen.findByText('120 entries');
    // refresh is the 9th positional argument of listRecentRequests.
    expect(vi.mocked(listRecentRequests).mock.calls.at(-1)?.[8]).toBe(false);

    const refreshButton = within(screen.getByText('Refresh').closest('div')!).getByRole('button', {
      name: 'Refresh',
    });
    fireEvent.click(refreshButton);
    await waitFor(() => expect(vi.mocked(listRecentRequests).mock.calls.at(-1)?.[8]).toBe(true));
  });
});

describe('RequestsTab sources', () => {
  // The source filter is listRecentRequests' 10th positional argument.
  const sourceFilterOfLastList = () => vi.mocked(listRecentRequests).mock.calls.at(-1)?.[9];

  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(getRequestMetrics).mockResolvedValue({
      generated_at: '2026-06-30T12:00:00.000Z',
      windows: [],
      source: 'interactive' as const,
    });
    vi.mocked(getRecentRequestsPerformance).mockResolvedValue({
      generated_at: '2026-06-30T12:00:00.000Z',
      days: 1,
      groups: [],
      truncated: false,
    });
    vi.mocked(getRecentRequestOffloads).mockResolvedValue({
      generated_at: '2026-06-30T12:00:00.000Z',
      days: 1,
      total_offloaded: 0,
      groups: [],
      truncated: false,
    });
    vi.mocked(getRecentRequestContent).mockResolvedValue({
      prompt: null,
      response: null,
      reasoning_content: null,
    });
    vi.mocked(listRecentRequests).mockResolvedValue({
      requests: [
        makeRequest({
          request_id: 'req_batch_1',
          batch_job_id: 'batch_0123456789abcdef',
          user_agent: 'hybridinference-batch-worker',
        }),
      ],
      total: 1,
      limit: 50,
      offset: 0,
      total_exact: true,
      has_more: false,
    });
  });

  afterEach(() => {
    vi.useRealTimers();
    cleanup();
  });

  it('lists only interactive requests on Recent Requests and points to the batch list', async () => {
    render(<RequestsTab />);

    await screen.findByText('gpt-4o-mini');
    expect(sourceFilterOfLastList()).toEqual({ source: 'interactive', batchId: undefined });
    expect(screen.getByRole('link', { name: 'Batches → Request log' })).toHaveAttribute(
      'href',
      '/dashboard/admin/batches/requests',
    );
    expect(screen.getByText('Request volume')).toBeInTheDocument();
    expect(getRequestMetrics).toHaveBeenCalled();
  });

  it('lists the batch requests of the batch the address names', async () => {
    render(<RequestsTab source="batch" initialBatchId="batch_0123456789abcdef" />);

    await screen.findByText('gpt-4o-mini');
    expect(sourceFilterOfLastList()).toEqual({
      source: 'batch',
      batchId: 'batch_0123456789abcdef',
    });
    expect(screen.getByRole('heading', { name: 'Batch request log' })).toBeInTheDocument();
    // What runs or waits now is not logged yet: the pages that show it are named.
    expect(screen.getByRole('link', { name: 'Batches' })).toHaveAttribute(
      'href',
      '/dashboard/admin/batches',
    );
    expect(screen.getByRole('link', { name: 'Models' })).toHaveAttribute(
      'href',
      '/dashboard/admin/batches/models',
    );
    // What describes interactive traffic stays on Recent Requests.
    expect(screen.queryByText('Request volume')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Clear errors…' })).toBeNull();
    expect(getRequestMetrics).not.toHaveBeenCalled();
    expect(getRecentRequestsPerformance).not.toHaveBeenCalled();
    expect(getRecentRequestOffloads).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole('button', { name: 'Clear batch filter' }));
    await waitFor(() =>
      expect(sourceFilterOfLastList()).toEqual({ source: 'batch', batchId: undefined }),
    );
  });

  it("narrows to a row's batch when its batch is clicked, without expanding the row", async () => {
    render(<RequestsTab source="batch" />);

    const chip = await screen.findByTitle(/^batch batch_0123456789abcdef/);
    // Shortened to fit the column; the whole id is in the title.
    expect(chip).toHaveTextContent('batch_0123…cdef');
    expect(sourceFilterOfLastList()).toEqual({ source: 'batch', batchId: undefined });
    fireEvent.click(chip);

    await waitFor(() =>
      expect(sourceFilterOfLastList()).toEqual({
        source: 'batch',
        batchId: 'batch_0123456789abcdef',
      }),
    );
    expect(screen.getByRole('button', { name: 'Clear batch filter' })).toBeInTheDocument();
    expect(screen.getByTitle('batch_0123456789abcdef')).toHaveTextContent('batch_0123…cdef');
    expect(getRecentRequestContent).not.toHaveBeenCalled();
  });

  it('shows the columns that tell batch attempts apart, time first', async () => {
    render(<RequestsTab source="batch" />);
    await screen.findByText('gpt-4o-mini');

    // No user, client, decode or turns: the batch worker is the client, never
    // streams, and its batch leads to the owner.
    expect(screen.getAllByRole('columnheader').map((th) => th.textContent)).toEqual([
      'Time',
      'Batch',
      'Model',
      'Status',
      'Latency',
      'Tokens',
      'Cost',
    ]);
    const cells = screen.getAllByRole('row')[1].querySelectorAll('td');
    expect(cells).toHaveLength(7);
    expect(cells[1]).toHaveTextContent('batch_0123…cdef');
    expect(cells[2]).toHaveTextContent('gpt-4o-mini');
    expect(cells[2]).toHaveTextContent('openai');
  });

  it('keeps every column on Recent Requests', async () => {
    render(<RequestsTab />);
    await screen.findByText('gpt-4o-mini');

    expect(screen.getAllByRole('columnheader').map((th) => th.textContent)).toEqual([
      'Model',
      'User',
      'Client',
      'Status',
      'Latency',
      'Decode',
      'Tokens',
      'Turns',
      'Cost',
      'Time',
    ]);
  });

  it('links the expanded row to the batch, without the fields batch work never changes', async () => {
    render(<RequestsTab source="batch" />);

    fireEvent.click(await screen.findByText('gpt-4o-mini'));
    expect(await screen.findByText('Batch:')).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'batch_0123456789abcdef' })).toHaveAttribute(
      'href',
      '/dashboard/admin/batches?batch=batch_0123456789abcdef',
    );
    // The owner is reached from here, with no user column above.
    expect(screen.getByRole('link', { name: 'Ada' })).toHaveAttribute(
      'href',
      expect.stringContaining('/dashboard/admin/users'),
    );
    expect(screen.getByText('Cached:')).toBeInTheDocument();
    for (const label of ['TTFT:', 'Stream:', 'User IP:', 'User agent:', 'Referer:']) {
      expect(screen.queryByText(label)).toBeNull();
    }
  });

  it('offers the outcomes that mean something for batch work', async () => {
    render(<RequestsTab source="batch" />);
    await screen.findByText('gpt-4o-mini');

    // The worker never streams, so no caller hangs up on it.
    openOptions(screen.getByRole('combobox', { name: 'Filter by outcome' }));
    expect(optionLabels()).toEqual(['All', 'Errors', 'Waiting for a GPU']);
    chooseOption('Filter by outcome', 'Waiting for a GPU');
    await waitFor(() =>
      expect(vi.mocked(listRecentRequests).mock.calls.at(-1)?.[4]).toBe('model_queued'),
    );
  });

  it('matches the model the address names exactly only while the filter shows it', async () => {
    vi.mocked(exportRequests).mockResolvedValue(undefined);
    render(<RequestsTab source="batch" initialModel="gemma-3-4b" initialOutcome="errors" />);
    await screen.findByText('gpt-4o-mini');

    // Its export takes the same model as the list.
    fireEvent.click(screen.getByRole('button', { name: 'Export JSONL' }));
    fireEvent.change(screen.getByLabelText('Start date (UTC)'), {
      target: { value: '2026-09-01' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Export' }));
    await waitFor(() =>
      expect(exportRequests).toHaveBeenCalledWith(
        expect.objectContaining({ modelId: 'gemma-3-4b', modelExact: true }),
      ),
    );

    // A model typed instead matches every id that contains it, as on Recent Requests.
    vi.useFakeTimers();
    fireEvent.change(screen.getByPlaceholderText('Filter by model…'), {
      target: { value: 'gemma' },
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(300);
    });
    expect(vi.mocked(listRecentRequests).mock.calls.at(-1)?.[3]).toBe('gemma');
    expect(vi.mocked(listRecentRequests).mock.calls.at(-1)?.[9]?.modelExact).toBeUndefined();
  });

  it('follows the address to another model or outcome, and ignores one it does not offer', async () => {
    const { rerender } = render(
      <RequestsTab
        source="batch"
        initialBatchId="batch_0123456789abcdef"
        initialOutcome="errors"
      />,
    );
    await screen.findByText('gpt-4o-mini');
    expect(vi.mocked(listRecentRequests).mock.calls[0][4]).toBe('errors');

    rerender(
      <RequestsTab source="batch" initialModel="gemma-3-4b" initialOutcome="model_queued" />,
    );
    await waitFor(() => {
      const last = vi.mocked(listRecentRequests).mock.calls.at(-1)!;
      expect([last[3], last[4], last[9]]).toEqual([
        'gemma-3-4b',
        'model_queued',
        { source: 'batch', batchId: undefined, modelExact: true },
      ]);
    });

    // Client disconnects are no outcome of batch work: every outcome instead.
    rerender(<RequestsTab source="batch" initialOutcome="client_disconnect" />);
    await waitFor(() => {
      const last = vi.mocked(listRecentRequests).mock.calls.at(-1)!;
      expect([last[3], last[4]]).toEqual([undefined, 'all']);
    });
  });

  it('leaves Recent Requests unfiltered by a model or outcome given to the batch list', async () => {
    render(<RequestsTab initialModel="gemma-3-4b" initialOutcome="errors" />);
    await screen.findByText('gpt-4o-mini');

    const last = vi.mocked(listRecentRequests).mock.calls.at(-1)!;
    expect([last[3], last[4]]).toEqual([undefined, 'all']);
    expect(screen.getByPlaceholderText('Filter by model…')).toHaveValue('');
  });

  it('names a GPU wait and a stop by the worker in batch words', async () => {
    vi.mocked(listRecentRequests).mockResolvedValue({
      requests: [
        makeRequest({
          request_id: 'req_queued',
          batch_job_id: 'batch_0123456789abcdef',
          status_code: 503,
          error: "UpstreamModelQueued: 503, message='Service Unavailable'",
        }),
        makeRequest({
          request_id: 'req_stopped',
          batch_job_id: 'batch_0123456789abcdef',
          status_code: 499,
          terminal_state: 'client_disconnect',
        }),
      ],
      total: 2,
      limit: 50,
      offset: 0,
      total_exact: true,
      has_more: false,
    });
    render(<RequestsTab source="batch" />);

    const queued = await screen.findByTitle(/^Waiting for a GPU: /);
    expect(queued).toHaveTextContent('503 · waiting for a GPU');
    expect(queued.className).toContain('violet');
    const stopped = screen.getByTitle(/^The batch worker stopped this attempt/);
    expect(stopped).toHaveTextContent('499');
    expect(stopped.className).toContain('amber');
    expect(screen.queryByTitle('Client disconnected before the stream completed')).toBeNull();

    fireEvent.click(queued);
    expect(await screen.findByText('Waiting for a GPU (not a failure):')).toBeInTheDocument();
  });

  it('exports the batch requests of the selected batch', async () => {
    vi.mocked(exportRequests).mockResolvedValue(undefined);
    render(<RequestsTab source="batch" initialBatchId="batch_0123456789abcdef" />);

    await screen.findByText('gpt-4o-mini');
    fireEvent.click(screen.getByRole('button', { name: 'Export JSONL' }));
    fireEvent.change(screen.getByLabelText('Start date (UTC)'), {
      target: { value: '2026-09-01' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Export' }));

    await waitFor(() =>
      expect(exportRequests).toHaveBeenCalledWith(
        expect.objectContaining({ source: 'batch', batchId: 'batch_0123456789abcdef' }),
      ),
    );
  });

  it('says when there is no batch request', async () => {
    vi.mocked(listRecentRequests).mockResolvedValue({
      requests: [],
      total: 0,
      limit: 50,
      offset: 0,
      total_exact: true,
      has_more: false,
    });
    render(<RequestsTab source="batch" />);

    expect(await screen.findByText('No batch requests found')).toBeInTheDocument();
    // Why a batch's own link can open empty.
    expect(
      screen.getByText(/requests still waiting or running are not listed/),
    ).toBeInTheDocument();
  });
});

describe('RequestsTab volume by source', () => {
  // listRecentRequests' 11th positional argument: the stretch, or null.
  const windowOfLastList = () => vi.mocked(listRecentRequests).mock.calls.at(-1)?.[10];
  const BAR = {
    start: '2026-06-30T11:00:00.000Z',
    end: '2026-06-30T12:00:00.000Z',
  };
  const metrics = () => ({
    generated_at: '2026-06-30T12:30:00.000Z',
    source: 'interactive' as const,
    windows: [
      {
        key: '1d',
        label: 'Last 24 hours',
        window_minutes: 1440,
        bucket_minutes: 60,
        total_requests: 100,
        success_requests: 95,
        error_requests: 5,
        client_disconnect_requests: 0,
        avg_latency_ms: 900,
        batch_requests: 300,
        batch_error_requests: 7,
        buckets: [
          {
            start_time: '2026-06-30T10:00:00.000Z',
            request_count: 60,
            success_count: 60,
            error_count: 0,
            client_disconnect_count: 0,
            avg_latency_ms: 800,
            batch_request_count: 0,
            batch_error_count: 0,
          },
          {
            start_time: BAR.start,
            request_count: 40,
            success_count: 35,
            error_count: 5,
            client_disconnect_count: 0,
            avg_latency_ms: 1050,
            batch_request_count: 300,
            batch_error_count: 7,
          },
        ],
      },
    ],
  });

  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(getRequestMetrics).mockResolvedValue(metrics());
    vi.mocked(getRecentRequestsPerformance).mockResolvedValue({
      generated_at: '2026-06-30T12:00:00.000Z',
      days: 1,
      groups: [],
      truncated: false,
    });
    vi.mocked(getRecentRequestOffloads).mockResolvedValue({
      generated_at: '2026-06-30T12:00:00.000Z',
      days: 1,
      total_offloaded: 0,
      groups: [],
      truncated: false,
    });
    vi.mocked(listRecentRequests).mockResolvedValue({
      requests: [makeRequest()],
      total: 1,
      limit: 50,
      offset: 0,
      total_exact: true,
      has_more: false,
    });
  });

  afterEach(cleanup);

  it('counts the requests callers made and stacks the batch requests on each bar', async () => {
    render(<RequestsTab />);

    const bar = await screen.findByRole('button', {
      name: `List the requests of ${formatRequestWindow(BAR)}`,
    });
    expect(getRequestMetrics).toHaveBeenCalledWith('interactive');
    // The figures leave the batch requests out; the card says how many there were.
    expect(screen.getByText('100')).toBeInTheDocument();
    expect(screen.getByText('300')).toBeInTheDocument();
    expect(screen.getByText(/violet/)).toBeInTheDocument();
    // The bar is the tallest: its 40 requests and 300 batch requests, stacked.
    expect(bar).toHaveStyle({ height: '100%' });
    const batch = bar.querySelector('[data-segment="batch"]') as HTMLElement;
    expect(batch.style.height).toBe(`${(300 / 340) * 100}%`);
    // Neutral ink, marked so dark mode can lighten it against the well.
    const ink = bar.querySelector('[data-segment="interactive"]') as HTMLElement;
    expect(ink).toHaveClass('bg-gray-900', 'request-volume-ink');
    expect(bar).toHaveAttribute('title', expect.stringContaining('300 batch (7 failed)'));
    // A bar with no batch requests has no batch segment.
    const quiet = screen.getAllByRole('button', { name: /^List the requests of / })[0];
    expect(quiet.querySelector('[data-segment="batch"]')).toBeNull();
  });

  it("lists a bar's requests when it is clicked, and the lookback once that is cleared", async () => {
    render(<RequestsTab />);
    const name = `List the requests of ${formatRequestWindow(BAR)}`;
    await screen.findByText('gpt-4o-mini');
    expect(windowOfLastList()).toBeNull();

    fireEvent.click(screen.getByRole('button', { name }));

    await waitFor(() => expect(windowOfLastList()).toEqual(BAR));
    expect(screen.getByRole('button', { name })).toHaveAttribute('aria-pressed', 'true');
    // Only that bar: the one beside it, an hour earlier, is not marked.
    const [earlier] = screen.getAllByRole('button', { name: /^List the requests of / });
    expect(earlier).toHaveAttribute('aria-pressed', 'false');
    // The stretch replaces the lookback, and leads to the same stretch's batch requests.
    expect(screen.getByText(formatRequestWindow(BAR))).toBeInTheDocument();
    expect(screen.queryByRole('combobox', { name: 'Lookback window' })).toBeNull();
    const link = screen.getByRole('link', { name: '300 batch requests in this window' });
    const href = new URL(link.getAttribute('href') ?? '', 'http://console');
    expect(href.pathname).toBe('/dashboard/admin/batches/requests');
    expect(Object.fromEntries(href.searchParams)).toEqual({ from: BAR.start, to: BAR.end });

    fireEvent.click(screen.getByRole('button', { name: 'Clear window filter' }));
    await waitFor(() => expect(windowOfLastList()).toBeNull());
    expect(screen.getByRole('combobox', { name: 'Lookback window' })).toBeInTheDocument();

    // Clicking the chosen bar again lets it go, as clearing does.
    fireEvent.click(screen.getByRole('button', { name }));
    await waitFor(() => expect(windowOfLastList()).toEqual(BAR));
    fireEvent.click(screen.getByRole('button', { name }));
    await waitFor(() => expect(windowOfLastList()).toBeNull());
  });

  it('keeps an error-heavy bar red instead of the neutral ink', async () => {
    const base = metrics();
    vi.mocked(getRequestMetrics).mockResolvedValue({
      ...base,
      windows: [
        {
          ...base.windows[0],
          buckets: [
            {
              start_time: BAR.start,
              request_count: 10,
              success_count: 2,
              error_count: 8,
              client_disconnect_count: 0,
              avg_latency_ms: 900,
              batch_request_count: 0,
              batch_error_count: 0,
            },
          ],
        },
      ],
    });
    render(<RequestsTab />);

    const bar = await screen.findByRole('button', {
      name: `List the requests of ${formatRequestWindow(BAR)}`,
    });
    const segment = bar.querySelector('[data-segment="interactive"]') as HTMLElement;
    expect(segment).toHaveClass('bg-red-400');
    expect(segment).not.toHaveClass('request-volume-ink');
  });

  it('opens the batch list on the stretch the address names', async () => {
    render(
      <RequestsTab source="batch" initialWindowStart={BAR.start} initialWindowEnd={BAR.end} />,
    );

    await screen.findByText('gpt-4o-mini');
    expect(windowOfLastList()).toEqual(BAR);
    expect(screen.getByText(formatRequestWindow(BAR))).toBeInTheDocument();
    // The batch list links to no batch list.
    expect(screen.queryByRole('link', { name: /in this window/ })).toBeNull();
  });

  it('ignores a stretch the address names out of order', async () => {
    render(
      <RequestsTab source="batch" initialWindowStart={BAR.end} initialWindowEnd={BAR.start} />,
    );

    await screen.findByText('gpt-4o-mini');
    expect(windowOfLastList()).toBeNull();
    expect(screen.getByRole('combobox', { name: 'Lookback window' })).toBeInTheDocument();
  });
});

describe('RequestsTab research export', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(getRequestMetrics).mockResolvedValue({
      generated_at: '2026-06-30T12:00:00.000Z',
      windows: [],
      source: 'interactive' as const,
    });
    vi.mocked(getRecentRequestsPerformance).mockResolvedValue({
      generated_at: '2026-06-30T12:00:00.000Z',
      days: 1,
      groups: [],
      truncated: false,
    });
    vi.mocked(getRecentRequestOffloads).mockResolvedValue({
      generated_at: '2026-06-30T12:00:00.000Z',
      days: 1,
      total_offloaded: 0,
      groups: [],
      truncated: false,
    });
    vi.mocked(listRecentRequests).mockResolvedValue({
      requests: [makeRequest()],
      total: 1,
      limit: 50,
      offset: 0,
      total_exact: true,
      has_more: false,
    });
    vi.mocked(exportRequests).mockResolvedValue(undefined);
  });

  afterEach(() => {
    cleanup();
  });

  function renderTab(researchConsent: boolean, exportEnabled = researchConsent): void {
    render(
      <SiteConfigProvider
        initialConfig={{
          ...buildTimeSiteConfig,
          features: { ...buildTimeSiteConfig.features, researchConsent },
          reportPanels: exportEnabled
            ? {
                research_export: 'Research consent only',
                content_export: 'Include prompts and responses',
              }
            : {},
        }}
      >
        <RequestsTab />
      </SiteConfigProvider>,
    );
  }

  it('offers the research export when its policy is installed', async () => {
    renderTab(true);

    await screen.findByText('gpt-4o-mini');
    fireEvent.click(screen.getByRole('button', { name: 'Export JSONL' }));
    fireEvent.change(screen.getByLabelText('Start date (UTC)'), {
      target: { value: '2026-09-01' },
    });
    fireEvent.click(screen.getByRole('checkbox', { name: 'Research consent only' }));
    fireEvent.click(screen.getByRole('button', { name: 'Export' }));

    await waitFor(() =>
      expect(exportRequests).toHaveBeenCalledWith(
        expect.objectContaining({ researchConsent: true }),
      ),
    );
  });

  it.each([true, false])(
    'hides raw and research exports without their policies (consent %s)',
    async (consent) => {
      renderTab(consent, false);

      await screen.findByText('gpt-4o-mini');
      fireEvent.click(screen.getByRole('button', { name: 'Export JSONL' }));
      fireEvent.change(screen.getByLabelText('Start date (UTC)'), {
        target: { value: '2026-09-01' },
      });
      expect(screen.queryByRole('checkbox', { name: 'Research consent only' })).toBeNull();
      expect(screen.queryByRole('checkbox', { name: 'Include prompts and responses' })).toBeNull();
      fireEvent.click(screen.getByRole('button', { name: 'Export' }));

      await waitFor(() => expect(exportRequests).toHaveBeenCalledOnce());
      expect(vi.mocked(exportRequests).mock.calls[0][0].researchConsent).toBeUndefined();
    },
  );
});

describe('RequestsTab filter submission and refresh timing', () => {
  function deferred<T>() {
    let resolve!: (value: T) => void;
    let reject!: (reason?: unknown) => void;
    const promise = new Promise<T>((res, rej) => {
      resolve = res;
      reject = rej;
    });
    return { promise, resolve, reject };
  }

  function makeResponse(
    overrides: Partial<AdminRecentRequestsResponse> = {},
  ): AdminRecentRequestsResponse {
    return {
      requests: [makeRequest()],
      total: 1,
      limit: 50,
      offset: 0,
      total_exact: true,
      has_more: false,
      ...overrides,
    };
  }

  function makePageRequests(prefix: string, modelId: string, count = 50): AdminRecentRequestItem[] {
    return Array.from({ length: count }, (_, i) =>
      makeRequest({ request_id: `${prefix}_${i}`, model_id: modelId }),
    );
  }

  beforeEach(() => {
    vi.clearAllMocks();
    vi.useFakeTimers();
    vi.mocked(getRequestMetrics).mockResolvedValue({
      generated_at: '2026-06-30T12:00:00.000Z',
      windows: [],
      source: 'interactive' as const,
    });
    vi.mocked(getRecentRequestsPerformance).mockResolvedValue({
      generated_at: '2026-06-30T12:00:00.000Z',
      days: 1,
      groups: [],
      truncated: false,
    });
    vi.mocked(getRecentRequestOffloads).mockResolvedValue({
      generated_at: '2026-06-30T12:00:00.000Z',
      days: 1,
      total_offloaded: 0,
      groups: [],
      truncated: false,
    });
    vi.mocked(listRecentRequests).mockResolvedValue(makeResponse());
  });

  afterEach(() => {
    vi.useRealTimers();
    cleanup();
  });

  async function flushMicrotasks(): Promise<void> {
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
  }

  it('sends a single refresh=true fetch when Refresh is clicked 100ms after typing, with no debounced follow-up', async () => {
    const refreshResponse = deferred<AdminRecentRequestsResponse>();
    vi.mocked(listRecentRequests)
      .mockResolvedValueOnce(makeResponse())
      .mockReturnValueOnce(refreshResponse.promise);

    render(<RequestsTab />);
    await flushMicrotasks();
    expect(screen.getByText('gpt-4o-mini')).toBeInTheDocument();
    expect(listRecentRequests).toHaveBeenCalledTimes(1);

    fireEvent.change(screen.getByPlaceholderText('Filter by model…'), {
      target: { value: 'claude-sonnet' },
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(100);
    });
    // Still inside the 300ms debounce window: no list fetch yet.
    expect(listRecentRequests).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
    await flushMicrotasks();

    expect(listRecentRequests).toHaveBeenCalledTimes(2);
    const refreshCall = vi.mocked(listRecentRequests).mock.calls[1];
    expect(refreshCall[1]).toBe(0);
    expect(refreshCall[3]).toBe('claude-sonnet');
    expect(refreshCall[8]).toBe(true);
    // Performance & offload panels sync to the visible draft in the same refresh.
    expect(getRecentRequestsPerformance).toHaveBeenLastCalledWith(
      expect.objectContaining({ modelId: 'claude-sonnet', refresh: true }),
    );
    expect(getRecentRequestOffloads).toHaveBeenLastCalledWith(
      expect.objectContaining({ modelId: 'claude-sonnet', refresh: true }),
    );

    await act(async () => {
      refreshResponse.resolve(
        makeResponse({
          requests: [makeRequest({ request_id: 'req_fresh', model_id: 'claude-sonnet-fresh' })],
          total: 77,
          total_exact: false,
          has_more: true,
        }),
      );
      await refreshResponse.promise;
    });

    // Advance past the original 300ms debounce window to 500ms total: no
    // follow-up refresh=false request may fire.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(400);
    });
    expect(listRecentRequests).toHaveBeenCalledTimes(2);
    expect(screen.getByText('claude-sonnet-fresh')).toBeInTheDocument();
    expect(screen.getByText('77+ entries')).toBeInTheDocument();
    expect(screen.getByText('(page 1)')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Next' })).toBeEnabled();
    expect(screen.queryByLabelText('Page number to jump to')).not.toBeInTheDocument();
  });

  it('keeps the newer Refresh rows and total when an earlier stale response resolves later', async () => {
    const staleResponse = deferred<AdminRecentRequestsResponse>();
    const newerFilterResponse = deferred<AdminRecentRequestsResponse>();
    const refreshResponse = deferred<AdminRecentRequestsResponse>();

    vi.mocked(listRecentRequests)
      .mockResolvedValueOnce(makeResponse())
      .mockReturnValueOnce(staleResponse.promise)
      .mockReturnValueOnce(newerFilterResponse.promise)
      .mockReturnValueOnce(refreshResponse.promise);

    render(<RequestsTab />);
    await flushMicrotasks();
    expect(listRecentRequests).toHaveBeenCalledTimes(1);

    const modelInput = screen.getByPlaceholderText('Filter by model…');

    // Start an earlier request that stays in flight.
    fireEvent.change(modelInput, { target: { value: 'old-model' } });
    fireEvent.keyDown(modelInput, { key: 'Enter' });
    await flushMicrotasks();
    expect(listRecentRequests).toHaveBeenCalledTimes(2);

    // Issue and settle a newer filter request so Refresh becomes interactive
    // while the older request is still pending.
    fireEvent.change(modelInput, { target: { value: 'new-model' } });
    fireEvent.keyDown(modelInput, { key: 'Enter' });
    await flushMicrotasks();
    expect(listRecentRequests).toHaveBeenCalledTimes(3);

    await act(async () => {
      newerFilterResponse.resolve(
        makeResponse({
          requests: [makeRequest({ request_id: 'req_mid', model_id: 'new-model-cached' })],
          total: 10,
          total_exact: true,
          has_more: false,
        }),
      );
      await newerFilterResponse.promise;
    });
    expect(screen.getByText('new-model-cached')).toBeInTheDocument();

    // Trigger Refresh and resolve it BEFORE the earlier stale request resolves.
    fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
    await flushMicrotasks();
    expect(listRecentRequests).toHaveBeenCalledTimes(4);
    expect(vi.mocked(listRecentRequests).mock.calls[3][8]).toBe(true);

    await act(async () => {
      refreshResponse.resolve(
        makeResponse({
          requests: [makeRequest({ request_id: 'req_fresh', model_id: 'new-model-fresh' })],
          total: 77,
          total_exact: false,
          has_more: true,
        }),
      );
      await refreshResponse.promise;
    });
    expect(screen.getByText('new-model-fresh')).toBeInTheDocument();
    expect(screen.getByText('77+ entries')).toBeInTheDocument();

    // Now the stale earlier response arrives late and must be discarded.
    await act(async () => {
      staleResponse.resolve(
        makeResponse({
          requests: [makeRequest({ request_id: 'req_stale', model_id: 'old-model-stale' })],
          total: 23,
          total_exact: true,
          has_more: false,
        }),
      );
      await staleResponse.promise;
    });

    expect(screen.getByText('new-model-fresh')).toBeInTheDocument();
    expect(screen.getByText('77+ entries')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Next' })).toBeEnabled();
    expect(screen.queryByText('old-model-stale')).not.toBeInTheDocument();
    expect(screen.queryByText('23 entries')).not.toBeInTheDocument();
  });

  it('sends one normal fetch on Enter, ignores duplicate Enter/debounce, and sends one refresh=true fetch on Refresh', async () => {
    render(<RequestsTab />);
    await flushMicrotasks();
    expect(listRecentRequests).toHaveBeenCalledTimes(1);

    const modelInput = screen.getByPlaceholderText('Filter by model…');
    fireEvent.change(modelInput, { target: { value: 'deepseek-v3' } });
    fireEvent.keyDown(modelInput, { key: 'Enter' });
    await flushMicrotasks();

    expect(listRecentRequests).toHaveBeenCalledTimes(2);
    expect(vi.mocked(listRecentRequests).mock.calls[1][1]).toBe(0);
    expect(vi.mocked(listRecentRequests).mock.calls[1][3]).toBe('deepseek-v3');
    expect(vi.mocked(listRecentRequests).mock.calls[1][8]).toBe(false);

    // Pressing Enter again with unchanged text does not issue a duplicate fetch.
    fireEvent.keyDown(modelInput, { key: 'Enter' });
    await flushMicrotasks();
    expect(listRecentRequests).toHaveBeenCalledTimes(2);

    // Waiting >300ms does not trigger a second debounced fetch.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(410);
    });
    expect(listRecentRequests).toHaveBeenCalledTimes(2);

    // Clicking Refresh after that sends exactly one refresh=true request.
    fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
    await flushMicrotasks();
    expect(listRecentRequests).toHaveBeenCalledTimes(3);
    expect(vi.mocked(listRecentRequests).mock.calls[2][1]).toBe(0);
    expect(vi.mocked(listRecentRequests).mock.calls[2][3]).toBe('deepseek-v3');
    expect(vi.mocked(listRecentRequests).mock.calls[2][8]).toBe(true);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(400);
    });
    expect(listRecentRequests).toHaveBeenCalledTimes(3);
  });

  it('does not fetch page 1 of the old filter when typing a new model on page 2', async () => {
    vi.mocked(listRecentRequests)
      .mockResolvedValueOnce(
        makeResponse({
          requests: makePageRequests('p1', 'gpt-4o'),
          total: 100,
          total_exact: true,
          has_more: true,
        }),
      )
      .mockResolvedValueOnce(
        makeResponse({
          requests: makePageRequests('p2', 'gpt-4o'),
          total: 100,
          offset: 50,
          total_exact: true,
          has_more: true,
        }),
      )
      .mockResolvedValueOnce(
        makeResponse({
          requests: makePageRequests('filtered', 'claude-3-7'),
          total: 50,
          offset: 0,
          total_exact: false,
          has_more: true,
        }),
      );

    render(<RequestsTab />);
    await flushMicrotasks();
    expect(listRecentRequests).toHaveBeenCalledTimes(1);

    // Move to page 2 (offset = 50).
    fireEvent.click(screen.getByRole('button', { name: 'Next' }));
    await flushMicrotasks();
    expect(listRecentRequests).toHaveBeenCalledTimes(2);
    expect(vi.mocked(listRecentRequests).mock.calls[1][1]).toBe(50);

    // Type a new model filter while on page 2.
    fireEvent.change(screen.getByPlaceholderText('Filter by model…'), {
      target: { value: 'claude-3-7' },
    });

    // No intermediate offset=0 fetch with the old filter at 0ms, 100ms, or 299ms.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(100);
    });
    expect(listRecentRequests).toHaveBeenCalledTimes(2);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(199);
    });
    expect(listRecentRequests).toHaveBeenCalledTimes(2);

    // Once the 300ms debounce expires (advancing to 500ms total), only one
    // fetch fires: offset=0 with the new model filter.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(201);
    });
    expect(listRecentRequests).toHaveBeenCalledTimes(3);
    const filteredCall = vi.mocked(listRecentRequests).mock.calls[2];
    expect(filteredCall[1]).toBe(0);
    expect(filteredCall[3]).toBe('claude-3-7');
    expect(filteredCall[8]).toBe(false);

    // total_exact=false + has_more=true presentation is preserved.
    expect(screen.getByText('50+ entries')).toBeInTheDocument();
    expect(screen.getByText('(page 1)')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Next' })).toBeEnabled();
    expect(screen.queryByLabelText('Page number to jump to')).not.toBeInTheDocument();
  });

  it('preserves page 2 offset on unchanged Refresh and resets offset to 0 on Refresh with changed draft filters', async () => {
    vi.mocked(listRecentRequests)
      .mockResolvedValueOnce(
        makeResponse({
          requests: makePageRequests('p1', 'gpt-4o'),
          total: 120,
          total_exact: true,
          has_more: true,
        }),
      )
      .mockResolvedValueOnce(
        makeResponse({
          requests: makePageRequests('p2', 'gpt-4o'),
          total: 120,
          offset: 50,
          total_exact: true,
          has_more: true,
        }),
      )
      .mockResolvedValueOnce(
        makeResponse({
          requests: makePageRequests('p2_refreshed', 'gpt-4o'),
          total: 120,
          offset: 50,
          total_exact: true,
          has_more: true,
        }),
      )
      .mockResolvedValueOnce(
        makeResponse({
          requests: [makeRequest({ request_id: 'req_llama', model_id: 'llama-4' })],
          total: 1,
          offset: 0,
          total_exact: true,
          has_more: false,
        }),
      );

    render(<RequestsTab />);
    await flushMicrotasks();

    // Move to page 2 (offset = 50).
    fireEvent.click(screen.getByRole('button', { name: 'Next' }));
    await flushMicrotasks();
    expect(listRecentRequests).toHaveBeenCalledTimes(2);
    expect(vi.mocked(listRecentRequests).mock.calls[1][1]).toBe(50);

    // Refresh without changing filters keeps offset=50.
    fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
    await flushMicrotasks();
    expect(listRecentRequests).toHaveBeenCalledTimes(3);
    expect(vi.mocked(listRecentRequests).mock.calls[2][1]).toBe(50);
    expect(vi.mocked(listRecentRequests).mock.calls[2][8]).toBe(true);

    // Type a new user filter on page 2 and click Refresh at 100ms: resets
    // offset to 0 and fires a single refresh=true request with no follow-up.
    fireEvent.change(screen.getByPlaceholderText('Search user ID, name, or email…'), {
      target: { value: 'ada' },
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(100);
    });
    expect(listRecentRequests).toHaveBeenCalledTimes(3);

    fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
    await flushMicrotasks();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(400);
    });

    expect(listRecentRequests).toHaveBeenCalledTimes(4);
    const changedRefreshCall = vi.mocked(listRecentRequests).mock.calls[3];
    expect(changedRefreshCall[1]).toBe(0);
    expect(changedRefreshCall[2]).toBe('ada');
    expect(changedRefreshCall[8]).toBe(true);
    expect(screen.getByText('llama-4')).toBeInTheDocument();
  });

  it('clears previous rows when a Refresh with changed draft filters fails, with no debounced follow-up', async () => {
    vi.mocked(listRecentRequests)
      .mockResolvedValueOnce(makeResponse())
      .mockRejectedValueOnce(new Error('backend timeout'));

    render(<RequestsTab />);
    await flushMicrotasks();
    expect(screen.getByText('gpt-4o-mini')).toBeInTheDocument();

    fireEvent.change(screen.getByPlaceholderText('Filter by model…'), {
      target: { value: 'gemma' },
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(100);
    });
    fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
    await flushMicrotasks();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(400);
    });

    expect(listRecentRequests).toHaveBeenCalledTimes(2);
    expect(screen.getByRole('alert')).toHaveTextContent(
      'The requests could not be loaded: backend timeout',
    );
    expect(screen.queryByText('gpt-4o-mini')).not.toBeInTheDocument();
  });
});

describe('formatRequestWindow', () => {
  it('names the day once when the stretch stays in it, and both days otherwise', () => {
    const start = new Date(2026, 5, 30, 11, 0);
    const sameDay = formatRequestWindow({
      start: start.toISOString(),
      end: new Date(2026, 5, 30, 12, 0).toISOString(),
    });
    expect(sameDay).toBe('Jun 30, 11:00 – 12:00');
    const acrossDays = formatRequestWindow({
      start: new Date(2026, 5, 30, 18, 0).toISOString(),
      end: new Date(2026, 6, 1, 0, 0).toISOString(),
    });
    expect(acrossDays).toBe('Jun 30, 18:00 – Jul 1, 00:00');
  });
});
