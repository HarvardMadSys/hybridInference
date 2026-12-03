// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { BatchDiagnosticsPanel } from './BatchDiagnosticsPanel';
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
    expect(done.textContent).toContain('$0.0021');

    const slow = screen.getByTestId('item-slow');
    expect(slow.textContent).toContain('failed · 504');
    expect(slow.textContent).toContain('timeout (504)');
    expect(slow.textContent).toContain('The upstream did not answer within its timeout.');
    expect(slow.textContent).toContain('unknown');

    expect(screen.getByTestId('item-again').textContent).toContain('Next try in 45 s');
    expect(screen.getByTestId('item-due').textContent).toContain('Due again; waits to be claimed');
    expect(screen.getByTestId('item-fresh').textContent).toContain('Waits to be claimed');
    expect(screen.getByTestId('item-stuck').textContent).toContain('host:9:dead');
    expect(screen.getByTestId('item-stuck').textContent).toContain(
      'Lease ran out 30 s ago: taken back at the next claim',
    );

    const attempts = screen.getByText('Every attempt by outcome').parentElement!;
    expect(within(attempts).getByText('retried').textContent).toBe('retriedupstream_error5');
    expect(within(attempts).getByText('abandoned').textContent).toBe('abandoned1');
    // Content-free: no prompt, no answer, and nothing said about an audit.
    expect(screen.queryByText(/audit/i)).toBeNull();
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

  it('shows a failed load as an error', async () => {
    vi.mocked(getAdminBatchItems).mockRejectedValue(new Error("Batch 'batch_1' not found"));
    render(<BatchDiagnosticsPanel batchId="batch_1" />);
    expect(await screen.findByText("Batch 'batch_1' not found")).toBeInTheDocument();
    await waitFor(() => expect(screen.queryByText('Loading requests')).toBeNull());
    expect(screen.queryByText('This batch has no requests.')).toBeNull();
  });
});
