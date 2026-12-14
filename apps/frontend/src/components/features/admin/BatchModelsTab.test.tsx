// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { BatchModelsTab } from './BatchModelsTab';
import {
  BatchHealthContext,
  MODEL_QUEUE_REFRESH_MS,
  type BatchHealthState,
} from './batchHealthContext';
import { BATCH_SETTINGS_PATH, LAB_MACHINES_PATH, batchModelErrorsHref } from './batchRoutes';
import { getModelQueue } from '@/lib/api/batches';
import type {
  BatchHealth,
  BatchHealthModel,
  BatchWorkerSnapshot,
  ModelQueue,
  ModelQueueJob,
  ModelQueueModel,
} from '@/lib/api/batches';

vi.mock('@/lib/api/batches', () => ({ getModelQueue: vi.fn(), getBatchHealth: vi.fn() }));

const NOW = 1_800_000_000;
const MIN = 60;
const HOUR = 3600;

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
    probing: [],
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
    default_concurrency: 128,
    yield_to_interactive: true,
    interactive_reserve: 0,
    role_concurrency: {},
    recent_seconds: 3600,
    models: [],
    workers: [
      { worker_id: 'host:1:abc', running: 8, stalled: 0, lease_expires_at: null, seen_at: NOW },
    ],
    paused: [],
    recent: [],
    this_worker: worker(),
    ...overrides,
  };
}

function job(overrides: Partial<ModelQueueJob> = {}): ModelQueueJob {
  return {
    job_id: '1001',
    state: 'PENDING',
    reason: null,
    partition: 'gpu_requeue',
    nodes: null,
    submitted_at: null,
    started_at: null,
    expected_start_at: null,
    ends_at: null,
    ...overrides,
  };
}

function hostModel(overrides: Partial<ModelQueueModel> = {}): ModelQueueModel {
  return {
    model: 'host-m',
    state: 'idle',
    job_name: null,
    last_request_at: null,
    walltime_seconds: 4 * HOUR,
    startup_estimate_seconds: 7 * MIN,
    partitions: 'gpu',
    constraint: null,
    avoided_nodes: [],
    jobs: [],
    gateway_models: [],
    batch_queued: 0,
    batch_running: 0,
    ...overrides,
  };
}

function queue(overrides: Partial<ModelQueue> = {}): ModelQueue {
  return {
    configured: true,
    error: null,
    cluster: 'FASRC',
    scheduler: 'slurm',
    generated_at: NOW,
    refreshed_at: NOW - 2 * MIN,
    started_at: NOW - 86_400,
    poll_interval_seconds: 60,
    policy: {
      pending_idle_cancel_seconds: 86_400,
      running_idle_stop_seconds: 300,
      renew_before_seconds: 1200,
      node_avoid_seconds: 21_600,
    },
    models: [],
    failed_nodes: [],
    ...overrides,
  };
}

/** gemma-3-4b waits for a GPU: the host's job for it waits for a node. */
const GEMMA_HOST = hostModel({
  model: 'google/gemma-3-4b-it',
  state: 'queued',
  job_name: 'od-gemma',
  gateway_models: ['gemma-3-4b'],
  batch_queued: 100,
  jobs: [
    job({
      job_id: '1001',
      reason: 'Priority',
      submitted_at: NOW - 2 * HOUR,
      expected_start_at: NOW + 30 * MIN,
    }),
  ],
});

/** One model in each state a model can be in. */
function everyState(): BatchHealth {
  return health({
    models: [
      model({ model_id: 'running-m', running: 8, ready: 1192, max_concurrency: 64, room: 56 }),
      model({ model_id: 'gemma-3-4b', ready: 100, oldest_ready_at: NOW - 2 * HOUR }),
      model({ model_id: 'full-m', ready: 5, interactive: 64, room: 0 }),
      model({
        model_id: 'retry-m',
        backing_off: 3,
        retrying: 3,
        next_retry_at: NOW + 40,
      }),
      model({ model_id: 'errors-m', ready: 4 }),
      model({ model_id: 'lab-m', ready: 2, lab_paused: true }),
      model({
        model_id: 'stopped-m',
        ready: 3,
        max_concurrency: 0,
        effective_concurrency: 0,
        room: 0,
      }),
    ],
    this_worker: worker({
      models_waiting_for_capacity: [{ model_id: 'gemma-3-4b', since: NOW - 2 * HOUR }],
      model_holds: [
        { model_id: 'gemma-3-4b', reason: 'queued', until: NOW + 2 * MIN },
        { model_id: 'errors-m', reason: 'failures', until: NOW + 2 * MIN },
      ],
      failure_streaks: { 'running-m': 2, 'errors-m': 5 },
    }),
  });
}

function state(overrides: Partial<BatchHealthState> = {}): BatchHealthState {
  return {
    health: health(),
    error: null,
    loading: false,
    refreshedAt: NOW - 10,
    refresh: vi.fn(async () => {}),
    ...overrides,
  };
}

function renderTab(value: BatchHealthState = state()) {
  return render(
    <BatchHealthContext.Provider value={value}>
      <BatchModelsTab />
    </BatchHealthContext.Provider>,
  );
}

/** Lets timers and settled reads run. */
async function advance(ms: number) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
}

function row(testId: string) {
  return within(screen.getByTestId(testId));
}

let visibility: 'visible' | 'hidden' = 'visible';

beforeEach(() => {
  vi.clearAllMocks();
  vi.useFakeTimers();
  vi.setSystemTime(NOW * 1000);
  visibility = 'visible';
  vi.spyOn(document, 'visibilityState', 'get').mockImplementation(() => visibility);
  vi.mocked(getModelQueue).mockResolvedValue(queue({ configured: false }));
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
});

describe('BatchModelsTab: models with batch work', () => {
  it('lists stuck models first, then waiting and running ones', async () => {
    vi.mocked(getModelQueue).mockResolvedValue(queue({ models: [GEMMA_HOST] }));
    renderTab(state({ health: everyState() }));
    await advance(0);

    const [models] = screen.getAllByRole('table');
    const ids = within(models)
      .getAllByRole('row')
      .slice(1)
      .map((entry) => entry.getAttribute('data-testid'));
    expect(ids).toEqual([
      'model-errors-m',
      'model-lab-m',
      'model-stopped-m',
      'model-full-m',
      'model-gemma-3-4b',
      'model-retry-m',
      'model-running-m',
    ]);
    expect(screen.getByText('Updated 10 s ago')).toBeInTheDocument();
  });

  it('says why a model waits for a GPU, with its GPU job from the host', async () => {
    vi.mocked(getModelQueue).mockResolvedValue(queue({ models: [GEMMA_HOST] }));
    renderTab(state({ health: everyState() }));
    await advance(0);

    const gemma = row('model-gemma-3-4b');
    expect(gemma.getByText('Waiting for a GPU')).toBeInTheDocument();
    expect(
      gemma.getByText(
        'Its GPU job is waiting for a node (behind higher-priority jobs). Waiting for 2 h. Checks again in 2 min.',
      ),
    ).toBeInTheDocument();
    expect(gemma.getByText('100 requests')).toBeInTheDocument();
    expect(gemma.getByText('oldest 2 h')).toBeInTheDocument();
    // Said once under the table: a GPU wait is not an error.
    expect(
      screen.getByText(/Its requests wait without failing or being charged/),
    ).toBeInTheDocument();
  });

  it('explains each kind of GPU wait once, a lab model’s beside an on-demand one’s', async () => {
    const waits = everyState();
    waits.models.push(
      model({ model_id: 'lab-gpu-a', ready: 4, lab_routes: true }),
      model({ model_id: 'lab-gpu-b', ready: 3, lab_routes: true }),
    );
    waits.this_worker!.model_holds.push(
      { model_id: 'lab-gpu-a', reason: 'queued', until: NOW + 2 * MIN },
      { model_id: 'lab-gpu-b', reason: 'queued', until: NOW + 2 * MIN },
    );
    renderTab(state({ health: waits }));
    await advance(0);

    expect(row('model-lab-gpu-a').getByRole('link', { name: /Lab machines/ })).toHaveAttribute(
      'href',
      LAB_MACHINES_PATH,
    );
    expect(screen.getAllByText(/^A lab machine’s batch engine stops/)).toHaveLength(1);
    expect(screen.getAllByText(/^A model runs only while a GPU serves it/)).toHaveLength(1);
  });

  it('says only that the host has not started the model while the host is unknown', async () => {
    renderTab(state({ health: everyState() }));
    await advance(0);

    expect(
      row('model-gemma-3-4b').getByText(
        'Its GPU host has not started it yet. Waiting for 2 h. Checks again in 2 min.',
      ),
    ).toBeInTheDocument();
  });

  it('shows a running model’s slots and waiting requests in their own cells', async () => {
    renderTab(state({ health: everyState() }));
    await advance(0);

    const running = row('model-running-m');
    expect(running.getByText('Running')).toBeInTheDocument();
    expect(screen.getByTestId('model-running-m')).toHaveTextContent('8 of 64 slots');
    expect(running.getByText('64')).toHaveAttribute(
      'title',
      'Limit set for this model; the default is 128',
    );
    expect(running.getByText('1,192 requests')).toBeInTheDocument();
    // The state's own detail would repeat those two cells.
    expect(running.queryByText(/batch slots in use/)).toBeNull();
    // An error streak short of a pause, with how close the pause is.
    expect(running.getByText('2 errors in a row; pauses at 5')).toHaveAttribute(
      'title',
      'After 5 errors in a row the batch worker pauses the model.',
    );
  });

  it('says when every slot is taken, and where limits are set', async () => {
    renderTab(state({ health: everyState() }));
    await advance(0);

    const full = row('model-full-m');
    expect(full.getByText('Waiting for a free slot')).toBeInTheDocument();
    expect(
      full.getByText(
        'Interactive traffic takes its 64 batch slots: 64 interactive requests in flight',
      ),
    ).toBeInTheDocument();
    expect(full.getByText('64')).toHaveAttribute('title', 'The default batch limit');
    expect(screen.getByRole('link', { name: 'Settings → Batch concurrency' })).toHaveAttribute(
      'href',
      BATCH_SETTINGS_PATH,
    );
  });

  it('says when a model retries after errors', async () => {
    renderTab(state({ health: everyState() }));
    await advance(0);

    const retry = row('model-retry-m');
    expect(retry.getByText('Retrying after errors')).toBeInTheDocument();
    expect(retry.getByText('next try in 40 s')).toBeInTheDocument();
    expect(retry.getByText('3 requests')).toBeInTheDocument();
  });

  it('says when a model is paused after errors, linking to its errors in the Request log', async () => {
    renderTab(state({ health: everyState() }));
    await advance(0);

    const errors = row('model-errors-m');
    expect(errors.getByText('Paused after errors')).toBeInTheDocument();
    expect(errors.getByText('5 errors in a row; tries again in 2 min')).toBeInTheDocument();
    expect(errors.getByRole('link', { name: 'See the errors →' })).toHaveAttribute(
      'href',
      batchModelErrorsHref('errors-m'),
    );
    // The pause says it; the streak is not repeated.
    expect(errors.queryByText(/pauses at/)).toBeNull();
  });

  it('says when a model waits for lab machines switched off for batch work', async () => {
    renderTab(state({ health: everyState() }));
    await advance(0);

    const lab = row('model-lab-m');
    expect(lab.getByText('Waiting for lab machines')).toBeInTheDocument();
    expect(lab.getByRole('link', { name: 'Lab machines →' })).toHaveAttribute(
      'href',
      LAB_MACHINES_PATH,
    );
  });

  it('says when a model is stopped by a batch limit of 0', async () => {
    renderTab(state({ health: everyState() }));
    await advance(0);

    const stopped = row('model-stopped-m');
    expect(stopped.getByText('Stopped')).toBeInTheDocument();
    expect(
      stopped.getByText('Its batch limit is 0 (Settings → Batch concurrency)'),
    ).toBeInTheDocument();
    expect(screen.getByTestId('model-stopped-m')).toHaveTextContent('0 of 0 slots');
    expect(stopped.getByRole('link', { name: 'Batch concurrency →' })).toHaveAttribute(
      'href',
      BATCH_SETTINGS_PATH,
    );
  });

  it('says so when no batch request waits or runs', async () => {
    renderTab();
    await advance(0);

    expect(screen.getByText('No batch request is waiting or running.')).toBeInTheDocument();
    expect(screen.queryByText(/Batch limits are set/)).toBeNull();
  });

  it('shows a loading state until the first health read, and no error of its own after', async () => {
    const { rerender } = renderTab(state({ health: null, loading: true, refreshedAt: null }));
    await advance(0);
    expect(screen.getByText('Loading the models’ batch work')).toBeInTheDocument();

    // The section banner shows the failed read; the page does not repeat it.
    rerender(
      <BatchHealthContext.Provider
        value={state({ health: null, error: 'gateway away', refreshedAt: null })}
      >
        <BatchModelsTab />
      </BatchHealthContext.Provider>,
    );
    expect(
      screen.getByText('Not known until the state of batch processing can be read.'),
    ).toBeInTheDocument();
    expect(screen.queryByText(/gateway away/)).toBeNull();
    expect(screen.queryByTestId('batch-worker')).toBeNull();
  });

  it('reads both the health and the GPU host again on Refresh', async () => {
    const value = state();
    renderTab(value);
    await advance(0);
    expect(getModelQueue).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
    await advance(0);
    expect(value.refresh).toHaveBeenCalledTimes(1);
    expect(getModelQueue).toHaveBeenCalledTimes(2);
  });
});

describe('BatchModelsTab: on-demand GPU jobs', () => {
  function jobsQueue(): ModelQueue {
    return queue({
      models: [
        GEMMA_HOST,
        hostModel({
          model: 'Qwen/Qwen3-32B',
          state: 'queued',
          gateway_models: ['qwen3-32b'],
          batch_queued: 12,
          jobs: [job({ job_id: '1002', reason: 'Resources', submitted_at: NOW - 10 * MIN })],
        }),
        hostModel({
          model: 'mistral/Small',
          state: 'queued',
          gateway_models: ['mistral-small'],
          batch_queued: 1,
          jobs: [job({ job_id: '1003', reason: 'QOSMaxJobsPerUserLimit' })],
        }),
        hostModel({
          model: 'meta-llama/Llama-3.1-8B-Instruct',
          state: 'loading',
          job_name: 'od-llama',
          gateway_models: ['llama-3.1-8b'],
          batch_queued: 40,
          jobs: [
            job({
              job_id: '2001',
              state: 'RUNNING',
              nodes: 'node-3',
              started_at: NOW - 2 * MIN,
              ends_at: NOW + 4 * HOUR,
            }),
          ],
        }),
        hostModel({
          model: 'google/gemma-3-12b-it',
          state: 'serving',
          gateway_models: ['gemma-3-12b'],
          batch_queued: 0,
          jobs: [
            job({
              job_id: '3001',
              state: 'RUNNING',
              nodes: 'node-4',
              started_at: NOW - HOUR,
              ends_at: NOW + 3 * HOUR,
            }),
            job({ job_id: '3002', reason: 'Priority', submitted_at: NOW - 5 * MIN }),
          ],
        }),
        hostModel({
          model: 'allenai/olmo',
          gateway_models: ['olmo'],
          batch_queued: 7,
        }),
        hostModel({ model: 'idle/a', gateway_models: ['a'] }),
        hostModel({ model: 'idle/b' }),
      ],
      failed_nodes: [
        {
          node: 'node-7',
          jobs: ['od-llama'],
          last_failed_at: NOW - 10 * MIN,
          avoided_until: NOW + 5 * HOUR,
          avoided_by_all: false,
        },
      ],
    });
  }

  it('titles the section after the host and orders its jobs furthest from serving first', async () => {
    vi.mocked(getModelQueue).mockResolvedValue(jobsQueue());
    renderTab();
    await advance(0);

    expect(screen.getByRole('heading', { name: 'FASRC GPU jobs' })).toBeInTheDocument();
    expect(
      within(screen.getByRole('heading', { name: 'FASRC GPU jobs' }).closest('section')!).getByText(
        'Updated just now',
      ),
    ).toBeInTheDocument();
    const table = screen.getAllByRole('table').at(-1)!;
    expect(
      within(table)
        .getAllByRole('row')
        .slice(1)
        .map((entry) => entry.getAttribute('data-testid')),
    ).toEqual([
      'gpu-job-allenai/olmo',
      'gpu-job-google/gemma-3-4b-it',
      'gpu-job-Qwen/Qwen3-32B',
      'gpu-job-mistral/Small',
      'gpu-job-meta-llama/Llama-3.1-8B-Instruct',
      'gpu-job-google/gemma-3-12b-it',
    ]);
  });

  it('says in words why a job waits for a node, with the scheduler’s reason on hover', async () => {
    vi.mocked(getModelQueue).mockResolvedValue(jobsQueue());
    renderTab();
    await advance(0);

    const gemma = row('gpu-job-google/gemma-3-4b-it');
    expect(gemma.getByText('Waiting for a node')).toHaveAttribute(
      'title',
      'Job 1001 · PENDING (Priority) · partition gpu_requeue',
    );
    expect(gemma.getByText('behind higher-priority jobs')).toBeInTheDocument();
    expect(gemma.getByText('2 h ago')).toBeInTheDocument();
    expect(gemma.getByText('in 30 min')).toBeInTheDocument();
    expect(gemma.getByText('gemma-3-4b')).toBeInTheDocument();
    expect(gemma.getByText('100')).toBeInTheDocument();

    const qwen = row('gpu-job-Qwen/Qwen3-32B');
    expect(qwen.getByText('no free GPU of the right type')).toBeInTheDocument();
    expect(qwen.getByText('no estimate')).toBeInTheDocument();
    // A reason without words of its own stays as the scheduler gave it.
    expect(row('gpu-job-mistral/Small').getByText('QOSMaxJobsPerUserLimit')).toBeInTheDocument();
    // The raw scheduler words are not shown next to the plain state.
    expect(screen.queryByText(/PENDING/)).toBeNull();
  });

  it('says when a starting model will be ready, and until when a serving one serves', async () => {
    vi.mocked(getModelQueue).mockResolvedValue(jobsQueue());
    renderTab();
    await advance(0);

    const llama = row('gpu-job-meta-llama/Llama-3.1-8B-Instruct');
    expect(llama.getByText('Starting')).toBeInTheDocument();
    expect(llama.getByText('ready in about 5 min')).toBeInTheDocument();
    expect(llama.getByText('2 min ago')).toBeInTheDocument();

    const serving = row('gpu-job-google/gemma-3-12b-it');
    expect(serving.getByText('Serving')).toBeInTheDocument();
    expect(serving.getByText('until 3 h from now')).toBeInTheDocument();
    expect(serving.getByText('next job takes over at walltime')).toHaveAttribute(
      'title',
      'Job 3002 · PENDING (Priority) · partition gpu_requeue',
    );
  });

  it('gives a row to a model with batch requests waiting but no job, and folds the idle rest', async () => {
    vi.mocked(getModelQueue).mockResolvedValue(jobsQueue());
    renderTab();
    await advance(0);

    const olmo = row('gpu-job-allenai/olmo');
    expect(olmo.getByText('No job')).toBeInTheDocument();
    expect(olmo.getByText('7')).toBeInTheDocument();

    const idle = screen.getByTestId('idle-models');
    expect(within(idle).getByText('2 other models have no job')).toBeInTheDocument();
    expect(idle).toHaveTextContent('idle/a, idle/b');
    expect(screen.queryByTestId('gpu-job-idle/a')).toBeNull();
  });

  it('says which nodes are avoided after failures, and keeps the host’s policy folded', async () => {
    vi.mocked(getModelQueue).mockResolvedValue(jobsQueue());
    renderTab();
    await advance(0);

    const failed = screen.getByTestId('failed-node-7');
    expect(failed).toHaveTextContent('Avoiding node-7 for 5 h more: a job failed there.');
    expect(failed.getAttribute('title')).toContain('Failed jobs: od-llama');
    // Only some models keep off it: a note, not a warning.
    expect(failed).toHaveClass('text-gray-500');
    expect(failed).not.toHaveClass('text-amber-800');
    const how = screen.getByText('How on-demand models start').closest('details')!;
    expect(how).not.toHaveAttribute('open');
    expect(how).toHaveTextContent('a job waiting for a node is cancelled after 1 d');
    expect(how).toHaveTextContent('The host last read its scheduler’s queue 2 min ago');
  });

  it('joins no GPU job to a model the host does not serve', async () => {
    vi.mocked(getModelQueue).mockResolvedValue(jobsQueue());
    renderTab(
      state({
        health: health({
          models: [model({ model_id: 'unserved-m', ready: 4 })],
          this_worker: worker({
            model_holds: [{ model_id: 'unserved-m', reason: 'queued', until: NOW + 60 }],
          }),
        }),
      }),
    );
    await advance(0);

    expect(
      row('model-unserved-m').getByText(
        'Its GPU host has not started it yet. Checks again in 1 min.',
      ),
    ).toBeInTheDocument();
  });

  it('says in one line that no GPU host is configured, with the setting’s link', async () => {
    renderTab();
    await advance(0);

    expect(screen.getByText(/No on-demand GPU host is configured/)).toBeInTheDocument();
    expect(screen.getByText('MODEL_QUEUE_STATUS_URL')).toBeInTheDocument();
    expect(
      screen.getByRole('link', { name: 'Settings → Providers → Advanced settings' }),
    ).toHaveAttribute('href', '/dashboard/admin/settings?tab=providers#MODEL_QUEUE_STATUS_URL');
    expect(screen.queryByText(/GPU jobs/)).toBeNull();
  });

  it('reports a host that cannot be read, and shows no jobs', async () => {
    vi.mocked(getModelQueue).mockResolvedValue(
      queue({
        error: 'The queue status address refused the key (HTTP 401).',
        models: [GEMMA_HOST],
      }),
    );
    renderTab(state({ health: everyState() }));
    await advance(0);

    expect(
      screen.getByText('The queue status address refused the key (HTTP 401).'),
    ).toBeInTheDocument();
    expect(screen.queryByTestId('gpu-job-google/gemma-3-4b-it')).toBeNull();
    // Nor does a model's GPU wait name a job the host could not report.
    expect(row('model-gemma-3-4b').queryByText(/waiting for a node/)).toBeNull();
  });

  it('reports a failed read, and keeps the last jobs when a later one fails', async () => {
    vi.mocked(getModelQueue).mockRejectedValueOnce(new Error('Not Found'));
    renderTab();
    await advance(0);
    expect(screen.getByText('Not Found')).toBeInTheDocument();

    vi.mocked(getModelQueue)
      .mockResolvedValueOnce(jobsQueue())
      .mockRejectedValueOnce(new Error('gateway away'));
    await advance(MODEL_QUEUE_REFRESH_MS);
    expect(screen.queryByText('Not Found')).toBeNull();
    expect(screen.getByTestId('gpu-job-google/gemma-3-4b-it')).toBeInTheDocument();

    await advance(MODEL_QUEUE_REFRESH_MS);
    expect(
      screen.getByText(
        'Could not read the GPU host’s jobs again (gateway away); showing them as of 1 min ago.',
      ),
    ).toBeInTheDocument();
    expect(screen.getByTestId('gpu-job-google/gemma-3-4b-it')).toBeInTheDocument();
  });

  it('reads the host every minute only while the page is shown', async () => {
    renderTab();
    await advance(0);
    await advance(MODEL_QUEUE_REFRESH_MS);
    expect(getModelQueue).toHaveBeenCalledTimes(2);

    visibility = 'hidden';
    await advance(MODEL_QUEUE_REFRESH_MS * 3);
    expect(getModelQueue).toHaveBeenCalledTimes(2);

    visibility = 'visible';
    await act(async () => {
      document.dispatchEvent(new Event('visibilitychange'));
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(getModelQueue).toHaveBeenCalledTimes(3);
  });
});

describe('BatchModelsTab: the batch worker', () => {
  it('says the batch worker runs, naming no process while there is one', async () => {
    renderTab();
    await advance(0);

    expect(screen.getByTestId('batch-worker')).toHaveTextContent('Batch worker: running');
    expect(screen.queryByTestId('worker-host:1:abc')).toBeNull();
  });

  it('says when it hands over to a new release or is not running', async () => {
    const { rerender } = renderTab(
      state({ health: health({ this_worker: worker({ draining: true }) }) }),
    );
    await advance(0);
    expect(screen.getByTestId('batch-worker')).toHaveTextContent(
      'Batch worker: handing over to a new release',
    );

    rerender(
      <BatchHealthContext.Provider value={state({ health: health({ this_worker: null }) })}>
        <BatchModelsTab />
      </BatchHealthContext.Provider>,
    );
    expect(screen.getByTestId('batch-worker')).toHaveTextContent('Batch worker: not running');
  });

  it('lists the workers when several run batch work or one left requests behind', async () => {
    renderTab(
      state({
        health: health({
          workers: [
            {
              worker_id: 'host:1:abc',
              running: 8,
              stalled: 0,
              lease_expires_at: null,
              seen_at: NOW - 5,
            },
            {
              worker_id: 'host:2:def',
              running: 0,
              stalled: 2,
              lease_expires_at: null,
              seen_at: null,
            },
          ],
        }),
      }),
    );
    await advance(0);

    expect(screen.getByTestId('worker-host:1:abc')).toHaveTextContent(
      'host:1:abc (answered this page) · running 8 requests · seen 5 s ago',
    );
    expect(screen.getByTestId('worker-host:2:def')).toHaveTextContent(
      'host:2:def · running 0 requests · 2 requests left running when it stopped · not seen lately',
    );
  });
});
