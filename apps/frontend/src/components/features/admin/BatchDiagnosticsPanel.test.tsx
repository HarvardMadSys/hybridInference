// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { BatchDiagnosticsPanel } from './BatchDiagnosticsPanel';
import type { ModelLiveState } from './batchLiveState';
import { getAdminBatchItems } from '@/lib/api/batches';
import type { AdminBatchItemStatus, AdminBatchItemStatusPage } from '@/lib/api/batches';

vi.mock('@/lib/api/batches', () => ({ getAdminBatchItems: vi.fn() }));

const NOW = 1_800_000_000;

function item(overrides: Partial<AdminBatchItemStatus>): AdminBatchItemStatus {
  return {
    id: 1,
    custom_id: 'req-1',
    model_id: 'm',
    status: 'completed',
    attempts: 1,
    next_attempt_at: null,
    claimed_by: null,
    lease_expires_at: null,
    started_at: NOW - 30,
    completed_at: NOW - 10,
    status_code: 200,
    error: null,
    prompt_tokens: 12,
    completion_tokens: 3,
    cost_usd: 0.0021,
    cost_status: 'known',
    request_id: 'req_abc',
    ...overrides,
  };
}

const BREAKDOWN = {
  items: [
    { status: 'completed', code: null, items: 7, attempts: 9 },
    { status: 'failed', code: 'timeout', items: 2, attempts: 2 },
    { status: 'queued', code: 'upstream_error', items: 1, attempts: 3 },
  ],
  attempts: [
    { outcome: 'succeeded', code: null, attempts: 7 },
    { outcome: 'retry', code: 'upstream_error', attempts: 5 },
    { outcome: 'abandoned', code: null, attempts: 1 },
    { outcome: 'released', code: null, attempts: 64 },
  ],
};

function page(
  data: AdminBatchItemStatus[],
  more: boolean,
  breakdown: AdminBatchItemStatusPage['breakdown'] = null,
): AdminBatchItemStatusPage {
  return {
    generated_at: NOW,
    object: 'list',
    data,
    has_more: more,
    last_id: data.length ? data[data.length - 1].id : null,
    breakdown,
  };
}

afterEach(cleanup);
beforeEach(() => {
  vi.clearAllMocks();
});

describe('BatchDiagnosticsPanel', () => {
  it('breaks the batch down and shows where each request stands', async () => {
    vi.mocked(getAdminBatchItems).mockResolvedValue(
      page(
        [
          item({ id: 1, custom_id: 'done' }),
          item({
            id: 2,
            custom_id: 'slow',
            status: 'failed',
            status_code: 504,
            error: {
              code: 'timeout',
              status: 504,
              message: 'The upstream did not answer within its timeout.',
            },
            prompt_tokens: null,
            completion_tokens: null,
            cost_usd: null,
            cost_status: 'unknown',
          }),
          item({
            id: 3,
            custom_id: 'again',
            status: 'queued',
            attempts: 3,
            next_attempt_at: NOW + 45,
            completed_at: null,
            error: { code: 'upstream_error', status: 502, message: 'bad gateway' },
          }),
          item({
            id: 5,
            custom_id: 'due',
            status: 'queued',
            attempts: 1,
            next_attempt_at: NOW - 5,
            completed_at: null,
            error: { code: 'service_unavailable', status: 503, message: 'No provider' },
          }),
          item({
            id: 6,
            custom_id: 'fresh',
            status: 'queued',
            attempts: 0,
            next_attempt_at: null,
            completed_at: null,
          }),
          item({
            id: 4,
            custom_id: 'stuck',
            status: 'running',
            claimed_by: 'host:9:dead',
            lease_expires_at: NOW - 30,
            completed_at: null,
          }),
        ],
        false,
        BREAKDOWN,
      ),
    );
    render(<BatchDiagnosticsPanel batchId="batch_1" />);

    const done = await screen.findByTestId('item-done');
    expect(getAdminBatchItems).toHaveBeenCalledWith('batch_1', { status: '', after: 0 });
    expect(done.textContent).toContain('req_abc');
    expect(done.textContent).toContain('Ended 10 s ago');
    expect(done.textContent).toContain('20 s after its first start');
    expect(done.textContent).toContain('12 in · 3 out');
    // Under a cent reads as less than one, never as nothing; exact on hover.
    expect(within(done).getByText('<$0.01')).toHaveAttribute('title', '$0.002100');

    const slow = screen.getByTestId('item-slow');
    expect(slow.textContent).toContain('failed · 504');
    expect(slow.textContent).toContain('timeout (504)');
    expect(slow.textContent).toContain('The upstream did not answer within its timeout.');
    expect(slow.textContent).toContain('unknown');

    expect(screen.getByTestId('item-again').textContent).toContain(
      'Next try in 45 sAfter an error',
    );
    expect(screen.getByTestId('item-due').textContent).toContain('Waiting to retry');
    expect(screen.getByTestId('item-fresh').textContent).toContain('Waiting to start');
    // The worker and its lease are mechanisms: on hover only.
    const stuck = within(screen.getByTestId('item-stuck')).getByText(/Left by a stopped process/);
    expect(stuck.textContent).toBe('Left by a stopped process 30 s agoIt restarts automatically');
    expect(stuck.getAttribute('title')).toContain('host:9:dead');
    expect(screen.getByTestId('item-stuck').textContent).not.toMatch(/lease|host:9/i);

    const attempts = screen.getByText('Every attempt by outcome').parentElement!;
    expect(within(attempts).getByText('retried').textContent).toBe('retriedupstream_error5');
    expect(within(attempts).getByText('abandoned').textContent).toBe('abandoned1');
    // Attempts put back before they were sent are a wait, not an outcome.
    expect(within(attempts).queryByText('not sent')).toBeNull();
    // Content-free: no prompt, no answer, and nothing said about an audit.
    expect(screen.queryByText(/audit/i)).toBeNull();
  });

  it('says why a queued request waits from its model’s state', async () => {
    vi.mocked(getAdminBatchItems).mockResolvedValue(
      page(
        [
          item({
            id: 1,
            custom_id: 'gpu-due',
            model_id: 'gpu-m',
            status: 'queued',
            completed_at: null,
          }),
          // A model that waits for its GPU puts its request back with no error.
          item({
            id: 2,
            custom_id: 'gpu-later',
            model_id: 'gpu-m',
            status: 'queued',
            attempts: 0,
            next_attempt_at: NOW + 120,
            completed_at: null,
          }),
          item({
            id: 3,
            custom_id: 'full',
            model_id: 'busy-m',
            status: 'queued',
            completed_at: null,
          }),
          item({
            id: 4,
            custom_id: 'moving',
            model_id: 'ok-m',
            status: 'queued',
            attempts: 0,
            completed_at: null,
          }),
          item({
            id: 5,
            custom_id: 'reserved',
            model_id: 'reserved-m',
            status: 'queued',
            attempts: 0,
            completed_at: null,
          }),
        ],
        false,
      ),
    );
    const state = (
      kind: ModelLiveState['kind'],
      label: string,
      detail: string,
    ): ModelLiveState => ({
      kind,
      label,
      detail,
      tone: 'waiting',
    });
    render(
      <BatchDiagnosticsPanel
        batchId="batch_1"
        modelStates={{
          'gpu-m': state(
            'gpu_wait',
            'Waiting for a GPU',
            'Its GPU host has not started the model yet.',
          ),
          'busy-m': state('full', 'Waiting for a free slot', 'All 64 batch slots are in use'),
          'ok-m': state('running', 'Running', '8 of 64 batch slots in use'),
          'reserved-m': state(
            'reserved',
            'Stopped',
            'The interactive reserve (8 slots) is at least its batch limit (8), so no batch slot is ever free',
          ),
        }}
      />,
    );

    const due = within(await screen.findByTestId('item-gpu-due')).getByText('Waiting for a GPU');
    expect(due.getAttribute('title')).toBe('Its GPU host has not started the model yet.');
    expect(screen.getByTestId('item-gpu-later').textContent).toContain(
      'Next try in 2 minWaiting for a GPU',
    );
    expect(screen.getByTestId('item-full').textContent).toContain('Waiting for a free slot');
    // A model that runs keeps nothing waiting: the request is next in line.
    expect(screen.getByTestId('item-moving').textContent).toContain('Waiting to start');
    // A reserve that takes every slot stops the model as a limit of 0 does.
    const reserved = within(screen.getByTestId('item-reserved')).getByText('Stopped');
    expect(reserved.getAttribute('title')).toMatch(/^The interactive reserve \(8 slots\)/);
  });

  it('shows each request’s cost to the cent, exact on hover, and a lost answer as unknown', async () => {
    const lost = (id: number, custom_id: string, cost_usd: number | null) =>
      item({ id, custom_id, status: 'failed', cost_usd, cost_status: 'unknown' });
    vi.mocked(getAdminBatchItems).mockResolvedValue(
      page(
        [
          item({ id: 1, custom_id: 'priced', cost_usd: 0.7159 }),
          lost(2, 'lost-large', 0.29),
          lost(3, 'lost-small', 0.0042),
          lost(4, 'lost-only', null),
        ],
        false,
      ),
    );
    render(<BatchDiagnosticsPanel batchId="batch_1" />);

    const priced = await screen.findByTestId('item-priced');
    expect(within(priced).getByText('$0.72')).toHaveAttribute('title', '$0.715900');
    // What is known is a lower bound, so it is rounded down, never up.
    const large = within(screen.getByTestId('item-lost-large')).getByText(/^unknown/);
    expect(large.textContent).toBe('unknown (≥ $0.29)');
    expect(large.getAttribute('title')).toMatch(/^At least \$0\.290000\. An attempt was sent/);
    // Under a cent known: no "≥ <$0.01", the amount is on hover.
    const small = within(screen.getByTestId('item-lost-small')).getByText(/^unknown/);
    expect(small.textContent).toBe('unknown');
    expect(small.getAttribute('title')).toMatch(/^At least \$0\.004200\. /);
    const only = within(screen.getByTestId('item-lost-only')).getByText(/^unknown/);
    expect(only.textContent).toBe('unknown');
    expect(only.getAttribute('title')).toBe(
      'An attempt was sent upstream and its answer lost: what it cost is not known',
    );
  });

  it('lists only the requests of a status picked from the breakdown', async () => {
    vi.mocked(getAdminBatchItems).mockImplementation(async (_id, options) =>
      options?.status === 'failed'
        ? page([item({ id: 2, custom_id: 'only-failed', status: 'failed' })], false, BREAKDOWN)
        : page([item({ id: 1, custom_id: 'any' })], false, BREAKDOWN),
    );
    render(<BatchDiagnosticsPanel batchId="batch_1" />);
    await screen.findByTestId('item-any');

    fireEvent.click(screen.getByRole('button', { name: /^failed\s*timeout\s*2$/ }));
    expect(await screen.findByTestId('item-only-failed')).toBeInTheDocument();
    expect(getAdminBatchItems).toHaveBeenLastCalledWith('batch_1', { status: 'failed', after: 0 });
    expect(screen.queryByTestId('item-any')).toBeNull();
  });

  it('pages on from the last request shown, keeping the breakdown', async () => {
    vi.mocked(getAdminBatchItems).mockImplementation(async (_id, options) =>
      (options?.after ?? 0) === 0
        ? page([item({ id: 1, custom_id: 'first' })], true, BREAKDOWN)
        : page([item({ id: 2, custom_id: 'second' })], false),
    );
    render(<BatchDiagnosticsPanel batchId="batch_1" />);
    await screen.findByTestId('item-first');

    fireEvent.click(screen.getByRole('button', { name: 'Show more requests' }));
    expect(await screen.findByTestId('item-second')).toBeInTheDocument();
    expect(getAdminBatchItems).toHaveBeenLastCalledWith('batch_1', { status: '', after: 1 });
    expect(screen.getByTestId('item-first')).toBeInTheDocument();
    expect(screen.getByText('Requests by status and last error')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Show more requests' })).toBeNull();
  });

  it('leaves the attempts out when none was sent', async () => {
    vi.mocked(getAdminBatchItems).mockResolvedValue(
      page([item({ id: 1, custom_id: 'waits', status: 'queued', completed_at: null })], false, {
        items: [{ status: 'queued', code: null, items: 800, attempts: 64 }],
        attempts: [{ outcome: 'released', code: null, attempts: 64 }],
      }),
    );
    render(<BatchDiagnosticsPanel batchId="batch_1" />);
    await screen.findByTestId('item-waits');
    expect(screen.getByText('Requests by status and last error')).toBeInTheDocument();
    expect(screen.queryByText('Every attempt by outcome')).toBeNull();
    expect(screen.queryByText('not sent')).toBeNull();
  });

  it('says when no attempt was made yet', async () => {
    vi.mocked(getAdminBatchItems).mockResolvedValue(
      page([item({ id: 1, custom_id: 'fresh', status: 'queued', completed_at: null })], false, {
        items: [{ status: 'queued', code: null, items: 1, attempts: 0 }],
        attempts: [],
      }),
    );
    render(<BatchDiagnosticsPanel batchId="batch_1" />);
    await screen.findByTestId('item-fresh');
    expect(screen.getByText('No attempt yet.')).toBeInTheDocument();
  });

  it('shows a failed load as an error', async () => {
    vi.mocked(getAdminBatchItems).mockRejectedValue(new Error("Batch 'batch_1' not found"));
    render(<BatchDiagnosticsPanel batchId="batch_1" />);
    expect(await screen.findByText("Batch 'batch_1' not found")).toBeInTheDocument();
    await waitFor(() => expect(screen.queryByText('Loading requests')).toBeNull());
    expect(screen.queryByText('This batch has no requests.')).toBeNull();
  });

  describe('between reads', () => {
    beforeEach(() => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
    });
    afterEach(() => {
      vi.useRealTimers();
    });

    const firstReads = () =>
      vi.mocked(getAdminBatchItems).mock.calls.filter(([, options]) => (options?.after ?? 0) === 0)
        .length;

    const waiting = (generatedAt: number) => ({
      ...page(
        [
          item({
            id: 1,
            custom_id: 'later',
            status: 'queued',
            attempts: 1,
            next_attempt_at: generatedAt + 120,
            completed_at: null,
            error: { code: 'upstream_error', status: 502, message: 'bad gateway' },
          }),
        ],
        false,
        BREAKDOWN,
      ),
      generated_at: generatedAt,
    });

    it('reads again only on Reload, and says how old the read is', async () => {
      vi.mocked(getAdminBatchItems).mockImplementation(async () =>
        waiting(Math.floor(Date.now() / 1000)),
      );
      render(<BatchDiagnosticsPanel batchId="batch_1" />);
      await screen.findByTestId('item-later');
      expect(screen.getByText('As of just now')).toBeInTheDocument();

      // No timer: the counts read every request of the batch.
      await act(async () => {
        vi.advanceTimersByTime(60_000);
      });
      expect(firstReads()).toBe(1);
      const asOf = screen.getByText(/^As of /);
      expect(asOf.textContent).toBe('As of 1 min ago');
      expect(asOf).toHaveClass('text-gray-500');

      fireEvent.click(screen.getByRole('button', { name: 'Reload' }));
      await waitFor(() => expect(firstReads()).toBe(2));
      expect(getAdminBatchItems).toHaveBeenLastCalledWith('batch_1', { status: '', after: 0 });
      expect(await screen.findByText('As of just now')).toBeInTheDocument();
      expect(screen.getByText('Requests by status and last error')).toBeInTheDocument();
    });

    it('keeps the clock running for each request', async () => {
      vi.mocked(getAdminBatchItems).mockResolvedValue(waiting(Math.floor(Date.now() / 1000)));
      render(<BatchDiagnosticsPanel batchId="batch_1" />);
      expect((await screen.findByTestId('item-later')).textContent).toContain('Next try in 2 min');

      await act(async () => {
        vi.advanceTimersByTime(45_000);
      });
      expect(screen.getByTestId('item-later').textContent).toContain('Next try in 1 min');
    });

    it('keeps the rows when a Reload fails', async () => {
      vi.mocked(getAdminBatchItems)
        .mockResolvedValueOnce(waiting(Math.floor(Date.now() / 1000)))
        .mockRejectedValue(new Error('gateway is down'));
      render(<BatchDiagnosticsPanel batchId="batch_1" />);
      await screen.findByTestId('item-later');

      fireEvent.click(screen.getByRole('button', { name: 'Reload' }));
      expect(await screen.findByText('gateway is down')).toBeInTheDocument();
      expect(screen.getByTestId('item-later')).toBeInTheDocument();
    });
  });
});
