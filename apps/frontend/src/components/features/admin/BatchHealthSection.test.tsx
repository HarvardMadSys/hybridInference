// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import {
  BatchHealthSection,
  HEALTH_REFRESH_MS,
  healthProblems,
  modelState,
} from './BatchHealthSection';
import { agoText } from './batchHealthText';
import { getBatchHealth } from '@/lib/api/batches';
import type { BatchHealth, BatchHealthModel, BatchWorkerSnapshot } from '@/lib/api/batches';

vi.mock('@/lib/api/batches', () => ({ getBatchHealth: vi.fn() }));

const NOW = 1_800_000_000;

function model(overrides: Partial<BatchHealthModel> = {}): BatchHealthModel {
  return {
    model_id: 'm',
    running: 0,
    stalled: 0,
    ready: 0,
    backing_off: 0,
    paused: 0,
    held: 0,
    retrying: 0,
    ready_owners: 0,
    oldest_ready_at: null,
    next_retry_at: null,
    interactive: 0,
    max_concurrency: null,
    effective_concurrency: 64,
    room: 64,
    ...overrides,
  };
}

function worker(overrides: Partial<BatchWorkerSnapshot> = {}): BatchWorkerSnapshot {
  return {
    worker_id: 'host:1:abc',
    running: true,
    enabled: true,
    draining: false,
    items_running: 0,
    models_running: {},
    model_holds: [],
    models_waiting_for_capacity: [],
    failure_streaks: {},
    cooldown_failures: 5,
    owners_held: 0,
    shared_load_unavailable: false,
    ...overrides,
  };
}

function health(overrides: Partial<BatchHealth> = {}): BatchHealth {
  return {
    generated_at: NOW,
    enabled: true,
    default_concurrency: 64,
    yield_to_interactive: true,
    interactive_reserve: 0,
    role_concurrency: { free: 8, pro: 0 },
    recent_seconds: 3600,
    models: [],
    workers: [
      { worker_id: 'host:1:abc', running: 0, stalled: 0, lease_expires_at: null, seen_at: NOW },
    ],
    paused: [],
    recent: [],
    this_worker: worker(),
    ...overrides,
  };
}

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});
beforeEach(() => {
  vi.clearAllMocks();
});

describe('healthProblems', () => {
  it('reports nothing for a healthy worker', () => {
    expect(healthProblems(health({ models: [model({ running: 3, ready: 2 })] }))).toEqual([]);
  });

  it('says when batch processing is off, or this process has no worker', () => {
    const texts = healthProblems(health({ enabled: false, this_worker: null })).map((p) => p.text);
    expect(texts[0]).toMatch(/turned off \(BATCH_ENABLED\)/);
    expect(texts[1]).toMatch(/has no batch worker/);
  });

  it('says when this worker cannot read the shared load, and so starts nothing', () => {
    const [problem] = healthProblems(
      health({ this_worker: worker({ shared_load_unavailable: true }) }),
    );
    expect(problem.tone).toBe('error');
    expect(problem.text).toMatch(/starts no batch request until it can/);
  });

  it('says when ready work has no live worker', () => {
    const problems = healthProblems(
      health({
        models: [model({ ready: 4 })],
        workers: [],
        this_worker: worker({ running: false }),
      }),
    );
    expect(problems.map((p) => p.text)).toContain(
      '4 requests are ready, but no batch worker has been seen lately.',
    );
  });

  it('names stalled leases, a zero cap and a model held back here', () => {
    const texts = healthProblems(
      health({
        models: [
          model({ model_id: 'a', stalled: 2 }),
          model({ model_id: 'b', ready: 3, effective_concurrency: 0, max_concurrency: 0 }),
        ],
        this_worker: worker({
          model_holds: [{ model_id: 'c', reason: 'failures', until: NOW + 120 }],
        }),
      }),
    ).map((p) => p.text);
    expect(texts[0]).toMatch(/^2 running requests’ leases have run out/);
    expect(texts[1]).toBe(
      'Batch work on b is stopped: its cap is 0 (Settings → Batch Concurrency).',
    );
    expect(texts[2]).toMatch(
      /^This process starts no c request until .*5 attempts in a row failed\.$/,
    );
  });
});

describe('modelState', () => {
  it('explains ready work at capacity, with the interactive load it yields to', () => {
    const state = modelState(model({ ready: 5, running: 60, interactive: 4, room: 0 }), health());
    expect(state.text).toBe('At capacity');
    expect(state.help).toBe('Cap 64, 4 interactive in flight.');
  });

  it('explains ready work with room left by the owners’ batch quota', () => {
    const state = modelState(model({ ready: 5, running: 8, room: 56 }), health());
    expect(state.text).toBe('Room for 56 more');
    expect(state.help).toMatch(/role’s batch quota per worker \(free 8\)/);
  });

  it('puts a hold of this worker before capacity', () => {
    const state = modelState(
      model({ ready: 5 }),
      health({
        this_worker: worker({ model_holds: [{ model_id: 'm', reason: 'queued', until: NOW }] }),
      }),
    );
    expect(state.text).toMatch(/^Held here until/);
    expect(state.help).toMatch(/queuing requests for capacity/);
    expect(state.warn).toBe(true);
  });

  it('says how many failures in a row put a model on hold', () => {
    const state = modelState(
      model({ ready: 5 }),
      health({
        this_worker: worker({
          model_holds: [{ model_id: 'm', reason: 'failures', until: NOW + 60 }],
          cooldown_failures: 4,
        }),
      }),
    );
    expect(state.help).toBe('4 attempts in a row failed here.');
  });

  it('describes a model with no ready work by what it does', () => {
    expect(modelState(model({ running: 1 }), health()).text).toBe('Running');
    expect(modelState(model({ backing_off: 2 }), health()).text).toBe('Waiting out retries');
    expect(modelState(model({ paused: 2 }), health()).text).toBe('Paused');
  });
});

describe('agoText', () => {
  it('says "just now" for a time a second or so either side of now', () => {
    expect(agoText(NOW + 1, NOW)).toBe('just now');
    expect(agoText(NOW - 1.5, NOW)).toBe('just now');
    expect(agoText(NOW - 2, NOW)).toBe('2 s ago');
    expect(agoText(NOW - 600, NOW)).toBe('10 min ago');
  });
});

describe('BatchHealthSection', () => {
  it('shows each model, worker, pause and the last hour’s attempts', async () => {
    vi.mocked(getBatchHealth).mockResolvedValue(
      health({
        models: [
          model({
            model_id: 'glm',
            running: 6,
            stalled: 1,
            ready: 3,
            ready_owners: 2,
            backing_off: 2,
            next_retry_at: NOW + 40,
            paused: 5,
            retrying: 2,
            oldest_ready_at: NOW - 60,
            max_concurrency: 6,
            effective_concurrency: 6,
            room: 0,
          }),
        ],
        workers: [
          {
            worker_id: 'host:1:abc',
            running: 6,
            stalled: 0,
            lease_expires_at: NOW + 200,
            seen_at: NOW - 2,
          },
          {
            worker_id: 'host:2:def',
            running: 0,
            stalled: 1,
            lease_expires_at: NOW - 5,
            seen_at: null,
          },
        ],
        paused: [{ reason: 'quota', batches: 2, users: 1, until: NOW + 3600 }],
        recent: [
          { outcome: 'succeeded', code: null, attempts: 40 },
          { outcome: 'retry', code: 'timeout', attempts: 3 },
        ],
      }),
    );
    render(<BatchHealthSection />);

    const row = await screen.findByTestId('health-model-glm');
    expect(row.textContent).toContain('6 / 6*');
    expect(row.textContent).toContain('1 stalled');
    expect(row.textContent).toContain('oldest 1 min · 2 owners');
    expect(row.textContent).toContain('next in 40 s');
    expect(row.textContent).toContain('At capacity');
    expect(screen.getByTestId('health-worker-host:1:abc').textContent).toContain('this process');
    expect(screen.getByTestId('health-worker-host:1:abc').textContent).toContain('2 s ago');
    expect(screen.getByTestId('health-worker-host:2:def').textContent).toContain('not lately');
    expect(screen.getByTestId('health-paused-quota').textContent).toContain(
      'Daily quota spent: 2 batches of 1 owner',
    );
    expect(screen.getByText('retried').textContent).toBe('retriedtimeout3');
    const tile = (label: string) => screen.getByText(label, { selector: 'dt' }).parentElement!;
    expect(within(tile('Waiting')).getByText('10')).toBeInTheDocument();
    expect(tile('Last hour').textContent).toContain('40 succeeded · 3 retried');
    expect(screen.getByRole('status').textContent).toMatch(/lease has run out/);
  });

  it('counts failures in a row only for a model this process has not put on hold', async () => {
    vi.mocked(getBatchHealth).mockResolvedValue(
      health({
        models: [model({ model_id: 'held', ready: 2 }), model({ model_id: 'flaky', ready: 2 })],
        this_worker: worker({
          model_holds: [{ model_id: 'held', reason: 'failures', until: NOW + 120 }],
          failure_streaks: { held: 1, flaky: 2 },
        }),
      }),
    );
    render(<BatchHealthSection />);

    const held = await screen.findByTestId('health-model-held');
    expect(held.textContent).toContain('5 attempts in a row failed here.');
    expect(held.textContent).not.toContain('failures in a row here');
    expect(screen.getByTestId('health-model-flaky').textContent).toContain(
      '2 of 5 failures in a row here',
    );
  });

  it('says when nothing is open', async () => {
    vi.mocked(getBatchHealth).mockResolvedValue(health());
    render(<BatchHealthSection />);
    expect(await screen.findByText('No open batch requests')).toBeInTheDocument();
    expect(screen.getByText('No batch is paused.')).toBeInTheDocument();
  });

  it('asks again on its own while shown, and keeps the earlier state when that fails', async () => {
    vi.useFakeTimers();
    vi.mocked(getBatchHealth)
      .mockResolvedValueOnce(health({ models: [model({ model_id: 'first', running: 1 })] }))
      .mockRejectedValueOnce(new Error('gateway away'));
    render(<BatchHealthSection />);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(screen.getByTestId('health-model-first')).toBeInTheDocument();

    await act(async () => {
      await vi.advanceTimersByTimeAsync(HEALTH_REFRESH_MS);
    });
    expect(getBatchHealth).toHaveBeenCalledTimes(2);
    expect(screen.getByText(/Could not refresh \(gateway away\)/)).toBeInTheDocument();
    expect(screen.getByTestId('health-model-first')).toBeInTheDocument();
  });

  it('does not ask while the page is hidden', async () => {
    vi.useFakeTimers();
    vi.mocked(getBatchHealth).mockResolvedValue(health());
    const visibility = vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('hidden');
    render(<BatchHealthSection />);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(HEALTH_REFRESH_MS * 2);
    });
    expect(getBatchHealth).toHaveBeenCalledTimes(1);
    visibility.mockRestore();
  });

  it('refreshes on demand', async () => {
    vi.mocked(getBatchHealth).mockResolvedValue(health());
    render(<BatchHealthSection />);
    await screen.findByText('No open batch requests');
    fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
    await screen.findByText('No open batch requests');
    expect(getBatchHealth).toHaveBeenCalledTimes(2);
  });
});
