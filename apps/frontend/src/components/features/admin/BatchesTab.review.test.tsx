// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { BatchesTab } from './BatchesTab';
import {
  BATCH_HEALTH_REFRESH_MS,
  BatchHealthContext,
  MODEL_QUEUE_REFRESH_MS,
  type BatchHealthState,
} from './batchHealthContext';
import {
  adminCancelBatch,
  getAdminBatchItems,
  getAdminBatchRequests,
  getBatchSummary,
  getModelQueue,
  listAllBatches,
} from '@/lib/api/batches';
import type {
  AdminBatchSummary,
  AdminBatchUserSummary,
  BatchActivity,
  BatchHealth,
  BatchHealthModel,
  ConsoleBatch,
  ConsoleBatchPage,
  ModelQueue,
} from '@/lib/api/batches';

vi.mock('@/lib/api/batches', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/api/batches')>();
  return {
    FINAL_STATUSES: actual.FINAL_STATUSES,
    isCancellable: actual.isCancellable,
    getBatchSummary: vi.fn(),
    listAllBatches: vi.fn(),
    adminCancelBatch: vi.fn(),
    getAdminBatchRequests: vi.fn(),
    getModelQueue: vi.fn(),
    // A batch's requests table has tests of its own.
    getAdminBatchItems: vi.fn(() => new Promise(() => {})),
  };
});
const confirmRequests = vi.hoisted(() => [] as { run: () => Promise<void> }[]);
vi.mock('@/components/features/admin/confirm/useConfirmAction', () => ({
  useConfirmAction: () => ({
    request: (options: { run: () => Promise<void> }) => confirmRequests.push(options),
    dialog: null,
    busy: false,
  }),
}));

const NOW = Math.floor(Date.now() / 1000);
const HOUR = 3600;

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => {
    resolve = done;
  });
  return { promise, resolve };
}

function activity(overrides: Partial<BatchActivity> = {}): BatchActivity {
  return { running: 0, stalled: 0, queued: 0, deferred: 0, next_attempt_at: null, ...overrides };
}

/** An open batch whose ten requests all wait. */
function batch(id: string, overrides: Partial<ConsoleBatch> = {}): ConsoleBatch {
  return {
    id,
    user_id: `${id}-owner`,
    api_surface: 'openai_inline',
    input: 'inline',
    target: 'chat',
    endpoint: '/v1/chat/completions',
    status: 'in_progress',
    category: 'processing',
    phase: 'runnable',
    models: ['m'],
    request_counts: { total: 10, completed: 0, failed: 0 },
    cancelled: 0,
    expired: 0,
    usage: { input_tokens: 1, output_tokens: 1, total_tokens: 2, cached_input_tokens: 0 },
    cost_usd: 0,
    cost_unknown_attempts: 0,
    created_at: NOW - HOUR,
    started_at: NOW - HOUR,
    expires_at: NOW + 20 * HOUR,
    ended_at: null,
    results_expires_at: null,
    input_file_id: null,
    output_file_id: null,
    error_file_id: null,
    results_available: false,
    metadata: null,
    error: null,
    validation_error: null,
    protocol_profile: null,
    activity: activity({ queued: 10 }),
    ...overrides,
  };
}

function done(id: string, overrides: Partial<ConsoleBatch> = {}): ConsoleBatch {
  return batch(id, {
    status: 'completed',
    category: 'completed',
    request_counts: { total: 10, completed: 10, failed: 0 },
    ended_at: NOW - HOUR,
    activity: null,
    ...overrides,
  });
}

function page(data: ConsoleBatch[], hasMore = false): ConsoleBatchPage {
  return { object: 'list', data, has_more: hasMore, last_id: data.at(-1)?.id ?? null };
}

/** The open and the finished list the page reads, by the category it asks for. */
function lists(open: ConsoleBatch[], finished: ConsoleBatch[] = []) {
  vi.mocked(listAllBatches).mockImplementation(async (filters) =>
    filters?.category === 'processing' ? page(open) : page(finished),
  );
}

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
    lab_paused: false,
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
    role_concurrency: {},
    recent_seconds: 3600,
    models: [],
    workers: [],
    paused: [],
    recent: [],
    this_worker: {
      worker_id: 'host:1:abc',
      running: true,
      enabled: true,
      draining: false,
      items_running: 0,
      models_running: {},
      model_holds: [],
      models_waiting_for_capacity: [],
      probing: [],
      failure_streaks: {},
      cooldown_failures: 5,
      owners_held: 0,
      owner_holds: [],
      shared_load_unavailable: false,
    },
    ...overrides,
  };
}

/** The on-demand GPU host's jobs: none configured unless given. */
function gpuHost(overrides: Partial<ModelQueue> = {}): ModelQueue {
  return {
    configured: false,
    error: null,
    cluster: null,
    scheduler: null,
    generated_at: null,
    refreshed_at: null,
    started_at: null,
    poll_interval_seconds: null,
    policy: null,
    models: [],
    failed_nodes: [],
    ...overrides,
  };
}

/** gemma waits for a GPU: its upstream queued it 2 h ago, and checks again in 2 min. */
function gemmaWaits(): BatchHealth {
  return health({
    models: [model({ model_id: 'gemma', ready: 10 })],
    this_worker: {
      ...health().this_worker!,
      models_waiting_for_capacity: [{ model_id: 'gemma', since: NOW - 2 * HOUR }],
      model_holds: [{ model_id: 'gemma', reason: 'queued', until: NOW + 120 }],
    },
  });
}

/** The GPU host, configured, with gemma's job waiting for a node behind higher-priority jobs. */
const GEMMA_PENDING = gpuHost({
  configured: true,
  cluster: 'FASRC',
  models: [
    {
      model: 'google/gemma-3-4b-it',
      state: 'queued',
      job_name: 'gemma',
      last_request_at: null,
      walltime_seconds: 4 * HOUR,
      startup_estimate_seconds: 420,
      partitions: 'gpu',
      constraint: null,
      avoided_nodes: [],
      jobs: [
        {
          job_id: '1001',
          state: 'PENDING',
          reason: 'Priority',
          partition: 'gpu',
          nodes: null,
          submitted_at: NOW - HOUR,
          started_at: null,
          expected_start_at: null,
          ends_at: null,
        },
      ],
      gateway_models: ['gemma'],
      batch_queued: 10,
      batch_running: 0,
    },
  ],
});

function usage(overrides: Partial<AdminBatchUserSummary> = {}): AdminBatchUserSummary {
  return {
    user_id: 'owner-1',
    batches: 14,
    active: 2,
    requests: 12_400,
    completed: 12_000,
    failed: 200,
    cancelled: 100,
    expired: 50,
    cost_usd: 12.4,
    prompt_tokens: 12_900_000,
    completion_tokens: 4_200,
    unknown_cost_attempts: 0,
    cached_tokens: 250,
    cache_unrecorded_batches: 0,
    last_created_at: NOW - 2 * HOUR,
    ...overrides,
  };
}

function summary(users: AdminBatchUserSummary[]): AdminBatchSummary {
  const {
    user_id: _id,
    last_created_at: _last,
    user_name: _name,
    email: _email,
    ...totals
  } = users[0] ?? usage();
  return { users, totals };
}

const refreshHealth = vi.fn(async () => {});

function renderTab(props: { initialBatchId?: string } = {}, state: Partial<BatchHealthState> = {}) {
  const value: BatchHealthState = {
    health: health(),
    error: null,
    loading: false,
    // Read ten seconds before the page renders.
    refreshedAt: Date.now() / 1000 - 10,
    refresh: refreshHealth,
    ...state,
  };
  return render(
    <BatchHealthContext.Provider value={value}>
      <BatchesTab {...props} />
    </BatchHealthContext.Provider>,
  );
}

/** A section of the page by its heading. */
function section(title: string): HTMLElement {
  return screen.getByRole('region', { name: title });
}

afterEach(cleanup);
beforeEach(() => {
  vi.clearAllMocks();
  confirmRequests.length = 0;
  vi.mocked(getBatchSummary).mockResolvedValue(summary([]));
  vi.mocked(getModelQueue).mockResolvedValue(gpuHost());
});

describe('Open and finished batches', () => {
  it('lists every open batch at once, apart from the finished ones', async () => {
    lists([batch('open-1')], [done('done-1')]);
    renderTab();

    expect(await within(section('Open batches')).findByTestId('batch-open-1')).toBeInTheDocument();
    expect(
      await within(section('Finished batches')).findByTestId('batch-done-1'),
    ).toBeInTheDocument();
    expect(within(section('Open batches')).queryByTestId('batch-done-1')).toBeNull();
    expect(listAllBatches).toHaveBeenCalledWith(
      expect.objectContaining({ userId: '', category: 'processing', limit: 500 }),
    );
    expect(listAllBatches).toHaveBeenCalledWith({ userId: '', category: 'finished', after: null });
  });

  it('asks the gateway for finished batches only, in one read', async () => {
    lists([batch('open-1')], [done('done-1')]);
    renderTab();

    expect(
      await within(section('Finished batches')).findByTestId('batch-done-1'),
    ).toBeInTheDocument();
    expect(within(section('Finished batches')).queryByTestId('batch-open-1')).toBeNull();
    expect(
      vi.mocked(listAllBatches).mock.calls.filter(([f]) => f?.category !== 'processing'),
    ).toEqual([[{ userId: '', category: 'finished', after: null }]]);
  });

  it('lists one kind of finished batch at a time', async () => {
    lists([], [done('done-1')]);
    renderTab();
    await screen.findByTestId('batch-done-1');

    const filter = screen.getByRole('group', { name: 'Which finished batches' });
    fireEvent.click(within(filter).getByRole('button', { name: 'With failures' }));
    await waitFor(() =>
      expect(listAllBatches).toHaveBeenLastCalledWith(
        expect.objectContaining({ category: 'issues', after: null }),
      ),
    );
    expect(within(filter).getByRole('button', { name: 'With failures' })).toHaveAttribute(
      'aria-pressed',
      'true',
    );
  });

  it('says when either list is empty', async () => {
    lists([], []);
    renderTab();
    expect(await screen.findByText('No open batches.')).toBeInTheDocument();
    expect(await screen.findByText('No finished batch is stored.')).toBeInTheDocument();
  });

  it('pages the finished batches, asking for the same next page only once', async () => {
    const next = deferred<ConsoleBatchPage>();
    vi.mocked(listAllBatches).mockImplementation((filters) =>
      filters?.category === 'processing'
        ? Promise.resolve(page([]))
        : filters?.after
          ? next.promise
          : Promise.resolve(page([done('first-batch')], true)),
    );
    renderTab();
    const more = await within(section('Finished batches')).findByRole('button', {
      name: 'Show more',
    });
    fireEvent.click(more);
    fireEvent.click(more);
    const asked = vi.mocked(listAllBatches).mock.calls.filter(([filters]) => filters?.after);
    await act(async () => {
      next.resolve(page([done('second-batch')]));
      await next.promise;
    });
    expect(asked).toHaveLength(1);
    expect(screen.getAllByTestId('batch-second-batch')).toHaveLength(1);
  });
});

describe('Where each open batch stands', () => {
  it('sums up the open batches in batches, running first', async () => {
    lists([
      batch('waiting-new', { created_at: NOW - 60 }),
      batch('paused', { paused_until: NOW + 2 * HOUR, paused_reason: 'quota' }),
      batch('running-old', {
        created_at: NOW - 5 * HOUR,
        activity: activity({ running: 8, queued: 1192 }),
      }),
    ]);
    renderTab();

    const open = section('Open batches');
    await within(open).findByTestId('batch-running-old');
    expect(open.textContent).toContain('3 open batches: 1 running, 1 waiting, 1 paused.');
    const rows = within(open)
      .getAllByTestId(/^batch-/)
      .map((row) => row.dataset.testid);
    expect(rows).toEqual(['batch-running-old', 'batch-waiting-new', 'batch-paused']);
    expect(screen.getByTestId('batch-paused').textContent).toContain(
      'Daily quota spent; checked again in 2 h',
    );
  });

  it('tells a batch whose requests run from one whose model waits for a GPU', async () => {
    lists([
      batch('busy', {
        models: ['fast'],
        request_counts: { total: 5000, completed: 1197, failed: 3 },
        activity: activity({ running: 8, queued: 3792 }),
      }),
      batch('stuck', { models: ['gemma'], activity: activity({ queued: 10 }) }),
    ]);
    renderTab(
      {},
      {
        health: health({
          models: [
            model({ model_id: 'fast', running: 8, ready: 3792, room: 56 }),
            model({ model_id: 'gemma', ready: 10 }),
          ],
          this_worker: {
            ...health().this_worker!,
            models_waiting_for_capacity: [{ model_id: 'gemma', since: NOW - 2 * HOUR }],
            model_holds: [{ model_id: 'gemma', reason: 'queued', until: NOW + 120 }],
          },
        }),
      },
    );

    const busy = await screen.findByTestId('batch-busy');
    expect(within(busy).getByText('Running')).toBeInTheDocument();
    expect(busy.textContent).toContain('8 requests running now, 3,792 waiting');
    expect(busy.textContent).toContain('1,200 of 5,000 requests done');
    expect(busy.textContent).toContain('3 failed');
    expect(
      within(busy).getByRole('img', {
        name: '1,197 succeeded, 3 failed, 8 running, 3,792 waiting',
      }),
    ).toBeInTheDocument();

    const stuck = screen.getByTestId('batch-stuck');
    expect(within(stuck).getByText('Waiting for a GPU')).toBeInTheDocument();
    expect(stuck.textContent).toContain('gemma: its GPU host has not started it yet · for 2 h');
    expect(within(stuck).getByRole('link', { name: 'Models →' })).toHaveAttribute(
      'href',
      '/dashboard/admin/batches/models',
    );
    expect(stuck.textContent).not.toMatch(/In progress|this process|held/i);
  });

  it('estimates when a running batch finishes, and warns when its window closes first', async () => {
    const running = (id: string, expires: number) =>
      batch(id, {
        request_counts: { total: 10_000, completed: 6_000, failed: 400 },
        started_at: NOW - HOUR,
        expires_at: expires,
        activity: activity({ running: 4, queued: 3596 }),
      });
    lists([running('on-time', NOW + 24 * HOUR), running('late', NOW + 600)]);
    renderTab();

    // 6,400 done in an hour, 3,600 left: 34 minutes more, said to five minutes.
    expect((await screen.findByTestId('batch-on-time')).textContent).toContain('about 35 min left');
    expect(screen.getByTestId('batch-late').textContent).toContain(
      'Won’t finish before its window closes',
    );
  });

  it('shows a finished batch by how it ended, with its cost', async () => {
    lists(
      [],
      [
        done('mixed', {
          name: 'Nightly eval',
          request_counts: { total: 10, completed: 6, failed: 4 },
          category: 'issues',
          cost_usd: 0.0123,
          cost_unknown_attempts: 1,
        }),
      ],
    );
    renderTab();

    const row = await screen.findByTestId('batch-mixed');
    expect(row.textContent).toContain('Nightly eval');
    expect(row.textContent).toContain('Completed with failures');
    expect(row.textContent).toContain('4 of 10 requests failed');
    expect(row.textContent).toContain('6 of 10 requests succeeded');
    // To the cent, exact on hover.
    expect(within(row).getByText('$0.01')).toHaveAttribute('title', '$0.012300');
    expect(row.textContent).toContain('+ 1 unpriced attempt');
    expect(row.textContent).toContain('1 h ago');
    expect(within(row).queryByRole('button', { name: 'Cancel' })).toBeNull();
  });
});

describe('Why an open batch waits', () => {
  it('says a batch waits for its owner’s limit while their other batches run', async () => {
    lists([
      batch('a', {
        user_id: 'u',
        models: ['x'],
        created_at: NOW - 2 * HOUR,
        activity: activity({ running: 8, models: { x: { queued: 0, deferred: 0 } } }),
      }),
      batch('b', {
        user_id: 'u',
        models: ['y'],
        request_counts: { total: 500, completed: 0, failed: 0 },
        activity: activity({ queued: 500, models: { y: { queued: 500, deferred: 0 } } }),
      }),
      // Another owner's batch on the same model, with nothing of theirs running.
      batch('c', {
        user_id: 'v',
        models: ['y'],
        activity: activity({ queued: 10 }),
      }),
    ]);
    renderTab(
      {},
      {
        health: health({
          role_concurrency: { free: 8, pro: 16 },
          models: [
            model({ model_id: 'x', running: 8, room: 56 }),
            model({ model_id: 'y', ready: 510, room: 64 }),
          ],
          this_worker: {
            ...health().this_worker!,
            owner_holds: [{ user_id: 'u', reason: 'plan', running: 8, limit: 8 }],
          },
        }),
      },
    );

    const waiting = await screen.findByTestId('batch-b');
    expect(within(waiting).getByText('Waiting for its owner’s limit')).toBeInTheDocument();
    expect(waiting.textContent).toContain(
      'Its owner runs 8 batch requests in this gateway process, as many as their plan allows (8); this batch starts as those end',
    );
    const other = screen.getByTestId('batch-c');
    expect(within(other).getByText('Waiting to start')).toBeInTheDocument();
    expect(other.textContent).toContain('y: has free batch slots');
    expect(within(screen.getByTestId('batch-a')).getByText('Running')).toBeInTheDocument();
  });

  it('names the GPU job a batch’s model waits for', async () => {
    vi.mocked(getModelQueue).mockResolvedValue(GEMMA_PENDING);
    lists([batch('stuck', { models: ['gemma'], activity: activity({ queued: 10 }) })]);
    renderTab({}, { health: gemmaWaits() });

    const stuck = await screen.findByTestId('batch-stuck');
    await waitFor(() =>
      expect(stuck.textContent).toContain('gemma: its GPU job is waiting for a node · for 2 h'),
    );
    expect(within(stuck).getByText('Waiting for a GPU')).toBeInTheDocument();
    expect(getModelQueue).toHaveBeenCalledTimes(1);
  });

  it.each([
    ['is not configured', () => vi.mocked(getModelQueue).mockResolvedValue(gpuHost())],
    [
      'could not be read',
      () =>
        vi
          .mocked(getModelQueue)
          .mockResolvedValue({ ...GEMMA_PENDING, error: 'host unreachable', models: [] }),
    ],
    [
      'fails to answer',
      () => vi.mocked(getModelQueue).mockRejectedValue(new Error('500 Internal Server Error')),
    ],
  ])('words a GPU wait without the job when the GPU host %s', async (_case, answer) => {
    answer();
    lists([batch('stuck', { models: ['gemma'], activity: activity({ queued: 10 }) })]);
    renderTab({}, { health: gemmaWaits() });

    const stuck = await screen.findByTestId('batch-stuck');
    await waitFor(() => expect(getModelQueue).toHaveBeenCalledTimes(1));
    expect(stuck.textContent).toContain('gemma: its GPU host has not started it yet · for 2 h');
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('reads the GPU host only while a model of the open batches waits for a GPU', async () => {
    lists([batch('busy', { activity: activity({ running: 2, queued: 8 }) })]);
    renderTab({}, { health: health({ models: [model({ running: 2, ready: 8, room: 62 })] }) });
    await screen.findByTestId('batch-busy');
    // gemma waits for a GPU, but no open batch listed waits on it.
    cleanup();
    lists([batch('busy', { activity: activity({ running: 2, queued: 8 }) })]);
    renderTab({}, { health: gemmaWaits() });
    await screen.findByTestId('batch-busy');
    expect(getModelQueue).not.toHaveBeenCalled();
  });

  it('reads the GPU host again once a minute at most, and not while the page is hidden', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const visibility = vi.spyOn(document, 'visibilityState', 'get');
    try {
      vi.mocked(getModelQueue).mockResolvedValue(GEMMA_PENDING);
      lists([batch('stuck', { models: ['gemma'], activity: activity({ queued: 10 }) })]);
      renderTab({}, { health: gemmaWaits() });
      await screen.findByTestId('batch-stuck');
      await waitFor(() => expect(getModelQueue).toHaveBeenCalledTimes(1));

      // The open batches are read again every 15 s; the GPU host is not.
      await act(async () => {
        vi.advanceTimersByTime(BATCH_HEALTH_REFRESH_MS);
      });
      await act(async () => {
        document.dispatchEvent(new Event('visibilitychange'));
      });
      expect(getModelQueue).toHaveBeenCalledTimes(1);

      await act(async () => {
        vi.advanceTimersByTime(MODEL_QUEUE_REFRESH_MS - BATCH_HEALTH_REFRESH_MS);
      });
      expect(getModelQueue).toHaveBeenCalledTimes(2);

      visibility.mockReturnValue('hidden');
      await act(async () => {
        vi.advanceTimersByTime(MODEL_QUEUE_REFRESH_MS);
      });
      expect(getModelQueue).toHaveBeenCalledTimes(2);
      visibility.mockReturnValue('visible');
      await act(async () => {
        document.dispatchEvent(new Event('visibilitychange'));
      });
      expect(getModelQueue).toHaveBeenCalledTimes(3);
    } finally {
      visibility.mockRestore();
      vi.useRealTimers();
    }
  });
});

describe('Owner filter', () => {
  it('narrows both lists to the owner selected under usage, shown as a chip until cleared', async () => {
    vi.mocked(getBatchSummary).mockResolvedValue(
      summary([usage({ user_id: 'owner-1', user_name: 'Ada', email: 'ada@x.test' })]),
    );
    lists([batch('open-1')], [done('done-1')]);
    renderTab();

    const ada = within(await screen.findByTestId('usage-owner-1')).getByRole('button', {
      name: 'Ada',
    });
    // The usage table is below the lists: selecting an owner there brings them into view.
    const scrollToOpen = vi.fn();
    section('Open batches').scrollIntoView = scrollToOpen;
    fireEvent.click(ada);
    expect(scrollToOpen).toHaveBeenCalledTimes(1);
    await waitFor(() =>
      expect(listAllBatches).toHaveBeenCalledWith(
        expect.objectContaining({ userId: 'owner-1', category: 'processing' }),
      ),
    );
    expect(listAllBatches).toHaveBeenCalledWith({
      userId: 'owner-1',
      category: 'finished',
      after: null,
    });
    expect(ada).toHaveAttribute('aria-pressed', 'true');
    // Each list says whose batches it shows.
    for (const title of ['Open batches', 'Finished batches']) {
      expect(within(section(title)).getByTestId('owner-chip').textContent).toBe('Owner: Ada×');
    }

    // Selecting the owner again lists every owner, without scrolling.
    fireEvent.click(ada);
    await waitFor(() => expect(screen.queryByTestId('owner-chip')).toBeNull());
    expect(scrollToOpen).toHaveBeenCalledTimes(1);
    expect(listAllBatches).toHaveBeenLastCalledWith(expect.objectContaining({ userId: '' }));
  });

  it('lists every owner again from the chip', async () => {
    vi.mocked(getBatchSummary).mockResolvedValue(
      summary([usage({ user_id: 'owner-1', user_name: 'Ada' })]),
    );
    lists([batch('open-1')], [done('done-1')]);
    renderTab();
    fireEvent.click(
      within(await screen.findByTestId('usage-owner-1')).getByRole('button', { name: 'Ada' }),
    );
    fireEvent.click(
      within(section('Finished batches')).getByRole('button', {
        name: 'Show every owner’s batches',
      }),
    );
    await waitFor(() => expect(screen.queryByTestId('owner-chip')).toBeNull());
    expect(listAllBatches).toHaveBeenLastCalledWith(expect.objectContaining({ userId: '' }));
  });

  it('narrows the lists from a batch’s owner too', async () => {
    lists([batch('open-1', { user_id: 'u-9', user_name: 'Bo' })]);
    renderTab();

    fireEvent.click(
      within(await screen.findByTestId('batch-open-1')).getByRole('button', { name: 'Bo' }),
    );
    expect(
      (await within(section('Open batches')).findByTestId('owner-chip')).textContent,
    ).toContain('Bo');
    await waitFor(() =>
      expect(listAllBatches).toHaveBeenCalledWith(expect.objectContaining({ userId: 'u-9' })),
    );
  });

  it('ignores a list answer for an earlier owner', async () => {
    vi.mocked(getBatchSummary).mockResolvedValue(summary([usage({ user_id: 'new-owner' })]));
    const old = deferred<ConsoleBatchPage>();
    vi.mocked(listAllBatches).mockImplementation((filters) =>
      filters?.category !== 'processing'
        ? Promise.resolve(page([]))
        : filters?.userId === 'new-owner'
          ? Promise.resolve(page([batch('new-filter-batch')]))
          : old.promise,
    );
    renderTab();
    fireEvent.click(await screen.findByRole('button', { name: 'new-owner' }));
    await screen.findByTestId('batch-new-filter-batch');
    await act(async () => {
      old.resolve(page([batch('old-filter-batch')]));
      await old.promise;
    });
    expect(screen.queryByTestId('batch-old-filter-batch')).toBeNull();
  });
});

describe('Usage by owner', () => {
  it('counts each owner’s batches, requests and cost, with no stat tiles', async () => {
    vi.mocked(getBatchSummary).mockResolvedValue(
      summary([
        usage({ unknown_cost_attempts: 1066 }),
        usage({ user_id: 'owner-2', active: 0, failed: 0, expired: 0 }),
      ]),
    );
    lists([]);
    renderTab();

    const row = await screen.findByTestId('usage-owner-1');
    expect(row.textContent).toContain('14 (2 open)');
    expect(row.textContent).not.toContain('%');
    expect(row.textContent).toContain('$12.40');
    expect(row.textContent).toContain('+ 1,066 unpriced attempts');
    expect(row.textContent).toContain('2 h ago');
    // The count, and under it how many failed (expired ones with them).
    const requests = within(row).getByText('12,400');
    expect(requests.textContent).toBe('12,400200 failed or expired');
    expect(within(requests).getByText('200 failed or expired')).toHaveClass('text-red-700');
    expect(requests).toHaveAttribute(
      'title',
      expect.stringContaining('Tokens: 12.9M in, 4,200 out, 250 cached.'),
    );
    // None failed: nothing under the count.
    expect(screen.getByTestId('usage-owner-2').textContent).not.toContain('failed');
    expect(screen.getByTestId('usage-total').textContent).toContain('All owners');
    expect(screen.queryByText('Known cost')).toBeNull();
    expect(section('Usage by owner').textContent).toContain('finished ones are deleted');
  });
});

describe('Details', () => {
  it('opens one batch at a time, with its facts, requests and links', async () => {
    lists(
      [
        batch('open-1', {
          input: 'file',
          usage: {
            input_tokens: 12_900,
            output_tokens: 4_200,
            total_tokens: 17_100,
            cached_input_tokens: 250,
          },
        }),
      ],
      [
        done('failed-1', {
          status: 'failed',
          category: 'issues',
          error: { message: 'The input file has no request.' },
          usage: { input_tokens: 0, output_tokens: 0, total_tokens: 0, cached_input_tokens: 0 },
        }),
      ],
    );
    vi.mocked(getAdminBatchRequests).mockResolvedValue({
      object: 'list',
      data: [],
      has_more: false,
      last_id: null,
    });
    renderTab();

    const row = await screen.findByTestId('batch-open-1');
    fireEvent.click(within(row).getByRole('button', { name: 'Details' }));
    const details = screen.getByTestId('details-open-1');
    const facts = within(details).getByRole('list', { name: 'About this batch' }).textContent;
    // The facts are set apart by dots, the cached input inside the tokens.
    expect(facts).toBe(
      'Chat completions·JSONL file·Window closes in 20 h·12.9K in (250 cached) · 4,200 out tokens',
    );
    expect(within(details).getByText('Requests')).toBeInTheDocument();
    // The actions come before the requests table, which can run long.
    const order = within(details)
      .getAllByText(/^(Show prompts and answers|Request log →|Requests)$/)
      .map((element) => element.textContent);
    expect(order).toEqual(['Show prompts and answers', 'Request log →', 'Requests']);
    expect(getAdminBatchItems).toHaveBeenCalledWith('open-1', { status: '', after: 0 });
    expect(within(details).getByRole('link', { name: 'Request log →' })).toHaveAttribute(
      'href',
      '/dashboard/admin/batches/requests?batch=open-1',
    );

    // Prompts are an audited read: only on request, and said so.
    expect(getAdminBatchRequests).not.toHaveBeenCalled();
    const prompts = within(details).getByRole('button', { name: 'Show prompts and answers' });
    expect(prompts).toHaveAttribute('title', expect.stringContaining('audit log'));
    fireEvent.click(prompts);
    expect(await screen.findByTestId('requests-open-1')).toBeInTheDocument();
    expect(getAdminBatchRequests).toHaveBeenCalledWith('open-1', 0);
    // They open right under the button, above the requests table.
    expect(
      screen
        .getByTestId('requests-open-1')
        .compareDocumentPosition(within(details).getByText('Requests')) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();

    // Another batch's details close the first.
    fireEvent.click(
      within(screen.getByTestId('batch-failed-1')).getByRole('button', { name: 'Details' }),
    );
    expect(screen.queryByTestId('details-open-1')).toBeNull();
    expect(screen.getByTestId('details-failed-1').textContent).toContain(
      'Why it failed:The input file has no request.',
    );
    // A batch that used no token says nothing of tokens.
    expect(
      within(screen.getByTestId('details-failed-1')).getByRole('list', {
        name: 'About this batch',
      }).textContent,
    ).not.toContain('tokens');
    fireEvent.click(screen.getByRole('button', { name: 'Hide details' }));
    expect(screen.queryByTestId('details-failed-1')).toBeNull();
  });

  it('opens the batch its address names', async () => {
    lists([batch('open-1')], [done('done-1')]);
    renderTab({ initialBatchId: 'done-1' });

    expect(await screen.findByTestId('details-done-1')).toBeInTheDocument();
    expect(
      within(screen.getByTestId('batch-done-1')).getByRole('button', { name: 'Hide details' }),
    ).toHaveAttribute('aria-expanded', 'true');
    expect(screen.queryByRole('region', { name: 'Batch done-1' })).toBeNull();
  });

  it('opens a batch its address names that no list holds, on its own', async () => {
    lists([batch('open-1')], [done('done-1')]);
    renderTab({ initialBatchId: 'old-batch' });

    const alone = await screen.findByRole('region', { name: 'Batch old-batch' });
    expect(within(alone).getByTestId('details-old-batch')).toBeInTheDocument();
    // Read by an effect, which on a busy machine runs after the region shows.
    await waitFor(() =>
      expect(getAdminBatchItems).toHaveBeenCalledWith('old-batch', { status: '', after: 0 }),
    );
    fireEvent.click(within(alone).getByRole('button', { name: 'Close' }));
    expect(screen.queryByRole('region', { name: 'Batch old-batch' })).toBeNull();
  });
});

describe('Refresh and cancel', () => {
  it('says when the state was read and reads everything again on Refresh', async () => {
    lists([batch('open-1')]);
    renderTab();
    await screen.findByTestId('batch-open-1');
    expect(screen.getByText('Updated 10 s ago')).toBeInTheDocument();

    const calls = vi.mocked(listAllBatches).mock.calls.length;
    fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
    expect(refreshHealth).toHaveBeenCalled();
    await waitFor(() => expect(vi.mocked(listAllBatches).mock.calls.length).toBe(calls + 2));
    expect(getBatchSummary).toHaveBeenCalledTimes(2);
  });

  it('reads the open batches again while shown, and lists one that finished meanwhile', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      let finishedNow = false;
      vi.mocked(listAllBatches).mockImplementation(async (filters) =>
        filters?.category === 'processing'
          ? page(finishedNow ? [] : [batch('moving')])
          : page(finishedNow ? [done('moving')] : []),
      );
      renderTab();
      await within(section('Open batches')).findByTestId('batch-moving');

      finishedNow = true;
      await act(async () => {
        vi.advanceTimersByTime(BATCH_HEALTH_REFRESH_MS);
      });
      expect(
        await within(section('Finished batches')).findByTestId('batch-moving'),
      ).toBeInTheDocument();
      expect(within(section('Open batches')).queryByTestId('batch-moving')).toBeNull();
      expect(screen.getByText('No open batches.')).toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });

  it('keeps a linked batch shown alone open while the open batches are read again', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      lists([batch('open-1')]);
      renderTab({ initialBatchId: 'old-batch' });
      await screen.findByTestId('details-old-batch');
      // The panel reads once it has mounted, which can come after it shows.
      await waitFor(() => expect(getAdminBatchItems).toHaveBeenCalledTimes(1));

      await act(async () => {
        vi.advanceTimersByTime(BATCH_HEALTH_REFRESH_MS);
      });
      await waitFor(() =>
        expect(
          vi.mocked(listAllBatches).mock.calls.filter(([f]) => f?.category === 'processing'),
        ).toHaveLength(2),
      );
      expect(screen.getByTestId('details-old-batch')).toBeInTheDocument();
      expect(getAdminBatchItems).toHaveBeenCalledTimes(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it('cancels an open batch after confirmation, keeping its owner', async () => {
    const open = batch('batch_r', { user_name: 'Ada', user_email: 'ada@x.test' });
    // The open list is read again after the cancel; hold that read.
    const reread = deferred<ConsoleBatchPage>();
    let cancelled = false;
    vi.mocked(listAllBatches).mockImplementation((filters) =>
      filters?.category !== 'processing'
        ? Promise.resolve(page([]))
        : cancelled
          ? reread.promise
          : Promise.resolve(page([open])),
    );
    // The cancel answer carries no owner labels.
    vi.mocked(adminCancelBatch).mockImplementation(async () => {
      cancelled = true;
      return {
        ...open,
        status: 'cancelling',
        user_name: undefined,
        user_email: undefined,
        activity: undefined,
      };
    });
    renderTab();
    const row = await screen.findByTestId('batch-batch_r');

    fireEvent.click(within(row).getByRole('button', { name: 'Cancel' }));
    expect(adminCancelBatch).not.toHaveBeenCalled();
    await act(async () => confirmRequests[0].run());
    expect(adminCancelBatch).toHaveBeenCalledWith('batch_r');
    // At once, from the cancel answer, with the owner the list gave.
    expect(within(row).getByRole('button', { name: 'Ada' })).toBeInTheDocument();
    expect(within(row).getByText('Cancelling')).toBeInTheDocument();
    expect(
      vi.mocked(listAllBatches).mock.calls.filter(([f]) => f?.category === 'processing'),
    ).toHaveLength(2);

    await act(async () => {
      reread.resolve(page([{ ...open, status: 'cancelling' }]));
      await reread.promise;
    });
    const after = screen.getByTestId('batch-batch_r');
    expect(within(after).getByText('Cancelling')).toBeInTheDocument();
    expect(within(after).queryByRole('button', { name: 'Cancel' })).toBeNull();
  });

  it('drops a read of the open batches made before a cancel that answers after it', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const open = batch('batch_r', { user_name: 'Ada' });
      const stale = deferred<ConsoleBatchPage>();
      let reads = 0;
      vi.mocked(listAllBatches).mockImplementation((filters) => {
        if (filters?.category !== 'processing') return Promise.resolve(page([]));
        reads += 1;
        // The second read is the poll under way when the cancel answers.
        if (reads === 2) return stale.promise;
        return Promise.resolve(page([reads === 1 ? open : { ...open, status: 'cancelling' }]));
      });
      vi.mocked(adminCancelBatch).mockResolvedValue({ ...open, status: 'cancelling' });
      renderTab();
      const row = await screen.findByTestId('batch-batch_r');
      await act(async () => {
        vi.advanceTimersByTime(BATCH_HEALTH_REFRESH_MS);
      });
      expect(reads).toBe(2);

      fireEvent.click(within(row).getByRole('button', { name: 'Cancel' }));
      await act(async () => confirmRequests[0].run());
      await waitFor(() => expect(reads).toBe(3));
      await act(async () => {
        stale.resolve(page([open]));
        await stale.promise;
      });
      const after = screen.getByTestId('batch-batch_r');
      expect(within(after).getByText('Cancelling')).toBeInTheDocument();
      expect(within(after).queryByRole('button', { name: 'Cancel' })).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });

  it('shows a failed read as an error, not as an empty list', async () => {
    vi.mocked(listAllBatches).mockRejectedValue(new Error('list is down'));
    vi.mocked(getBatchSummary).mockRejectedValue(new Error('summary is down'));
    renderTab();
    await waitFor(() => expect(screen.getAllByText('list is down')).toHaveLength(2));
    expect(await screen.findByText('summary is down')).toBeInTheDocument();
    expect(screen.queryByText('No open batches.')).toBeNull();
    expect(screen.queryByText('No finished batch is stored.')).toBeNull();
    expect(screen.queryByText('No owner has a stored batch.')).toBeNull();
  });
});

describe('Reading the lists again', () => {
  const processingReads = () =>
    vi.mocked(listAllBatches).mock.calls.filter(([f]) => f?.category === 'processing').length;
  const finishedFirstReads = () =>
    vi.mocked(listAllBatches).mock.calls.filter(([f]) => f?.category === 'finished' && !f?.after)
      .length;

  it('keeps the finished pages read with Show more when an open batch finishes', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      let finishedNow = false;
      vi.mocked(listAllBatches).mockImplementation(async (filters) => {
        if (filters?.category === 'processing') return page(finishedNow ? [] : [batch('moving')]);
        if (filters?.after === 'p1') return page([done('p2')]);
        return page(finishedNow ? [done('moving'), done('p1')] : [done('p1')], true);
      });
      renderTab();
      const finished = section('Finished batches');
      await within(finished).findByTestId('batch-p1');
      fireEvent.click(within(finished).getByRole('button', { name: 'Show more' }));
      fireEvent.click(
        within(await within(finished).findByTestId('batch-p2')).getByRole('button', {
          name: 'Details',
        }),
      );
      expect(screen.getByTestId('details-p2')).toBeInTheDocument();

      finishedNow = true;
      await act(async () => {
        vi.advanceTimersByTime(BATCH_HEALTH_REFRESH_MS);
      });
      expect(
        await within(finished).findByText(/1 batch finished since this list was read/),
      ).toBeInTheDocument();
      expect(screen.getByTestId('batch-p2')).toBeInTheDocument();
      expect(screen.getByTestId('details-p2')).toBeInTheDocument();
      expect(finishedFirstReads()).toBe(1);

      // On request, the list is read from the top again.
      fireEvent.click(within(finished).getByRole('button', { name: 'Show them' }));
      expect(await within(finished).findByTestId('batch-moving')).toBeInTheDocument();
      expect(finishedFirstReads()).toBe(2);
      expect(within(finished).queryByText(/finished since this list was read/)).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });

  it('keeps the details of an open batch that finishes beyond the finished batches listed', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      let finishedNow = false;
      const old = batch('old-open', { created_at: NOW - 72 * HOUR });
      vi.mocked(listAllBatches).mockImplementation(async (filters) =>
        filters?.category === 'processing'
          ? page(finishedNow ? [] : [old])
          : // Newest first: the batch, created three days ago, is not on the first page.
            page([done('newer')], true),
      );
      renderTab();
      fireEvent.click(
        within(await screen.findByTestId('batch-old-open')).getByRole('button', {
          name: 'Details',
        }),
      );
      expect(screen.getByTestId('details-old-open')).toBeInTheDocument();

      finishedNow = true;
      await act(async () => {
        vi.advanceTimersByTime(BATCH_HEALTH_REFRESH_MS);
      });
      const alone = await screen.findByRole('region', { name: 'Batch old-open' });
      expect(alone.textContent).toContain('It finished, and is not among the finished batches');
      expect(within(alone).getByTestId('details-old-open')).toBeInTheDocument();
      expect(finishedFirstReads()).toBe(2);
      // Under its row, then on its own: never on its own while the finished list was read.
      expect(
        vi.mocked(getAdminBatchItems).mock.calls.filter(([id]) => id === 'old-open'),
      ).toHaveLength(2);
    } finally {
      vi.useRealTimers();
    }
  });

  it('waits for a slow read of the open batches rather than replacing it', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const slow = deferred<ConsoleBatchPage>();
      let reads = 0;
      vi.mocked(listAllBatches).mockImplementation((filters) => {
        if (filters?.category !== 'processing') return Promise.resolve(page([]));
        reads += 1;
        return reads === 2 ? slow.promise : Promise.resolve(page([batch(`open-${reads}`)]));
      });
      renderTab();
      await screen.findByTestId('batch-open-1');

      await act(async () => {
        vi.advanceTimersByTime(BATCH_HEALTH_REFRESH_MS);
      });
      expect(processingReads()).toBe(2);
      // Slower than the timer: no tick starts another read meanwhile.
      await act(async () => {
        vi.advanceTimersByTime(3 * BATCH_HEALTH_REFRESH_MS);
      });
      expect(processingReads()).toBe(2);

      await act(async () => {
        slow.resolve(page([batch('open-2')]));
        await slow.promise;
      });
      expect(await screen.findByTestId('batch-open-2')).toBeInTheDocument();
      await act(async () => {
        vi.advanceTimersByTime(BATCH_HEALTH_REFRESH_MS);
      });
      await waitFor(() => expect(processingReads()).toBe(3));
    } finally {
      vi.useRealTimers();
    }
  });

  it('does not replace a slow first read or a slow Refresh with a timer read', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const slow = [deferred<ConsoleBatchPage>(), deferred<ConsoleBatchPage>()];
      let reads = 0;
      vi.mocked(listAllBatches).mockImplementation((filters) => {
        if (filters?.category !== 'processing') return Promise.resolve(page([]));
        reads += 1;
        // The first read on opening the page, and the read Refresh asks for.
        if (reads === 1) return slow[0].promise;
        if (reads === 2) return slow[1].promise;
        return Promise.resolve(page([batch(`open-${reads}`)]));
      });
      renderTab();
      await act(async () => {
        vi.advanceTimersByTime(3 * BATCH_HEALTH_REFRESH_MS);
      });
      expect(processingReads()).toBe(1);
      await act(async () => {
        slow[0].resolve(page([batch('open-1')]));
        await slow[0].promise;
      });
      expect(await screen.findByTestId('batch-open-1')).toBeInTheDocument();

      fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
      await waitFor(() => expect(processingReads()).toBe(2));
      await act(async () => {
        vi.advanceTimersByTime(3 * BATCH_HEALTH_REFRESH_MS);
      });
      expect(processingReads()).toBe(2);
      await act(async () => {
        slow[1].resolve(page([batch('open-2')]));
        await slow[1].promise;
      });
      expect(await screen.findByTestId('batch-open-2')).toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });

  it('reads the open batches at once on coming back to the page, and not while it is hidden', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const visibility = vi.spyOn(document, 'visibilityState', 'get');
    try {
      lists([batch('open-1')]);
      renderTab();
      await screen.findByTestId('batch-open-1');
      expect(processingReads()).toBe(1);

      visibility.mockReturnValue('hidden');
      await act(async () => {
        vi.advanceTimersByTime(BATCH_HEALTH_REFRESH_MS + 1000);
      });
      expect(processingReads()).toBe(1);

      visibility.mockReturnValue('visible');
      await act(async () => {
        document.dispatchEvent(new Event('visibilitychange'));
      });
      expect(processingReads()).toBe(2);
    } finally {
      visibility.mockRestore();
      vi.useRealTimers();
    }
  });

  it('lists a batch that finished between the reads of the two lists once, as finished', async () => {
    lists([batch('both'), batch('open-1')], [done('both')]);
    renderTab({ initialBatchId: 'both' });

    const finished = section('Finished batches');
    expect(await within(finished).findByTestId('batch-both')).toBeInTheDocument();
    expect(within(section('Open batches')).queryByTestId('batch-both')).toBeNull();
    expect(document.querySelectorAll('#batch-row-both')).toHaveLength(1);
    expect(screen.getAllByTestId('details-both')).toHaveLength(1);
    expect(section('Open batches').textContent).toContain('1 open batch:');
  });

  it('says no open batch is listed when the only one is listed as finished', async () => {
    lists([batch('both')], [done('both')]);
    renderTab();
    await within(section('Finished batches')).findByTestId('batch-both');
    expect(within(section('Open batches')).getByText('No open batches.')).toBeInTheDocument();
  });

  it('does not show a linked batch on its own while the lists of another owner load', async () => {
    const reads: ReturnType<typeof deferred<ConsoleBatchPage>>[] = [];
    vi.mocked(listAllBatches).mockImplementation((filters) => {
      if (!filters?.userId) {
        return Promise.resolve(
          filters?.category === 'processing'
            ? page([batch('linked', { user_id: 'u-9', user_name: 'Bo' })])
            : page([]),
        );
      }
      const read = deferred<ConsoleBatchPage>();
      reads.push(read);
      return read.promise;
    });
    renderTab({ initialBatchId: 'linked' });
    const row = await screen.findByTestId('batch-linked');
    expect(screen.getByTestId('details-linked')).toBeInTheDocument();

    fireEvent.click(within(row).getByRole('button', { name: 'Bo' }));
    await waitFor(() => expect(reads).toHaveLength(2));
    expect(screen.queryByRole('region', { name: 'Batch linked' })).toBeNull();
    await act(async () => {
      for (const read of reads) {
        read.resolve(
          page(read === reads[0] ? [batch('linked', { user_id: 'u-9', user_name: 'Bo' })] : []),
        );
        await read.promise;
      }
    });
    expect(await screen.findByTestId('details-linked')).toBeInTheDocument();
    expect(screen.queryByRole('region', { name: 'Batch linked' })).toBeNull();
    // Under its row before and after, never on its own between.
    expect(vi.mocked(getAdminBatchItems).mock.calls.filter(([id]) => id === 'linked')).toHaveLength(
      2,
    );
  });

  it('says when it lists only the newest open batches, with no button that a read would undo', async () => {
    const many = Array.from({ length: 500 }, (_, i) =>
      batch(`b${i}`, { created_at: NOW - i, models: [] }),
    );
    vi.mocked(listAllBatches).mockImplementation(async (filters) =>
      filters?.category === 'processing' ? page(many, true) : page([]),
    );
    renderTab();
    const open = section('Open batches');
    expect(
      await within(open).findByText(/^Showing the newest 500 open batches\./),
    ).toBeInTheDocument();
    // No "Show more" anywhere in the section, by text: naming each of the
    // 1,500 row buttons by role takes seconds in jsdom, past the test timeout.
    expect(within(open).queryByText(/show more/i)).toBeNull();
  });
});
