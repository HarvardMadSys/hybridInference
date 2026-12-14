import { describe, expect, it } from 'vitest';

import {
  LIVE_TONE_PILL,
  batchLiveState,
  batchProblems,
  gpuJobState,
  liveWorkerCount,
  modelLiveState,
  pendingReasonText,
  queueModelFor,
} from './batchLiveState';
import type {
  BatchActivity,
  BatchHealth,
  BatchHealthModel,
  BatchOwnerHold,
  BatchWorkerSnapshot,
  ConsoleBatch,
  ModelQueue,
  ModelQueueJob,
  ModelQueueModel,
} from '@/lib/api/batches';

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
    owner_holds: [],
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

function job(overrides: Partial<ModelQueueJob> = {}): ModelQueueJob {
  return {
    job_id: '42',
    state: 'PENDING',
    reason: null,
    partition: 'gpu',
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
    walltime_seconds: null,
    startup_estimate_seconds: null,
    partitions: null,
    constraint: null,
    avoided_nodes: [],
    jobs: [],
    gateway_models: ['m'],
    batch_queued: null,
    batch_running: null,
    ...overrides,
  };
}

function activity(overrides: Partial<BatchActivity> = {}): BatchActivity {
  return { running: 0, stalled: 0, queued: 0, deferred: 0, next_attempt_at: null, ...overrides };
}

function batch(overrides: Partial<ConsoleBatch> = {}): ConsoleBatch {
  return {
    id: 'batch_1',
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
    usage: { input_tokens: 0, output_tokens: 0, total_tokens: 0, cached_input_tokens: 0 },
    cost_usd: 0,
    cost_unknown_attempts: 0,
    created_at: NOW - HOUR,
    started_at: null,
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

describe('LIVE_TONE_PILL', () => {
  it('colours every tone', () => {
    expect(Object.keys(LIVE_TONE_PILL).sort()).toEqual([
      'blocked',
      'neutral',
      'running',
      'waiting',
    ]);
  });
});

describe('gpuJobState', () => {
  it('puts a pending job’s reason in words and keeps the scheduler’s own for a title', () => {
    const state = gpuJobState(
      hostModel({
        state: 'queued',
        jobs: [
          job({ reason: 'Priority', submitted_at: NOW - 10 * MIN, expected_start_at: NOW + HOUR }),
        ],
      }),
      NOW,
    );
    expect(state).toMatchObject({
      kind: 'pending',
      label: 'Waiting for a node',
      detail: 'behind higher-priority jobs',
      raw: 'PENDING (Priority)',
      since: NOW - 10 * MIN,
      expectedStart: NOW + HOUR,
    });
  });

  it('translates the reasons it knows and keeps the others as given', () => {
    expect(pendingReasonText('Resources')).toBe('no free GPU of the right type');
    expect(pendingReasonText('QOSMaxGRESPerUser')).toBe('QOSMaxGRESPerUser');
  });

  it('says a queued model waits for a node even before its job is listed', () => {
    expect(gpuJobState(hostModel({ state: 'queued' }), NOW)).toEqual({
      kind: 'pending',
      label: 'Waiting for a node',
      detail: undefined,
      raw: 'PENDING',
      since: undefined,
      expectedStart: null,
      job: undefined,
    });
  });

  it('says when a starting model will be ready, from its start and the host’s estimate', () => {
    const running = job({ state: 'RUNNING', started_at: NOW - MIN });
    const loading = (estimate: number | null) =>
      gpuJobState(
        hostModel({ state: 'loading', startup_estimate_seconds: estimate, jobs: [running] }),
        NOW,
      );
    expect(loading(6 * MIN)).toMatchObject({
      kind: 'starting',
      label: 'Starting',
      detail: 'ready in about 5 min',
      since: NOW - MIN,
    });
    expect(loading(30).detail).toBe('should be ready soon');
    expect(loading(null).detail).toBeUndefined();
  });

  it('says until when a serving job holds its GPU', () => {
    const serving = (ends: number) =>
      gpuJobState(
        hostModel({
          state: 'serving',
          jobs: [job({ state: 'RUNNING', started_at: NOW - HOUR, ends_at: ends })],
        }),
        NOW,
      );
    expect(serving(NOW + 3 * HOUR)).toMatchObject({
      kind: 'serving',
      label: 'Serving',
      detail: 'until 3 h from now',
      raw: 'RUNNING',
      since: NOW - HOUR,
    });
    expect(serving(NOW - MIN).detail).toBeUndefined();
  });

  it('says an idle model has no job', () => {
    expect(gpuJobState(hostModel(), NOW)).toEqual({ kind: 'none', label: 'No job', raw: 'idle' });
  });

  it('goes by the jobs when the host reports a state of its own', () => {
    expect(
      gpuJobState(hostModel({ state: 'warming', jobs: [job({ state: 'RUNNING' })] }), NOW).kind,
    ).toBe('serving');
    expect(gpuJobState(hostModel({ state: 'warming', jobs: [job()] }), NOW).kind).toBe('pending');
    expect(gpuJobState(hostModel({ state: 'warming' }), NOW)).toMatchObject({
      kind: 'none',
      raw: 'warming',
    });
  });
});

describe('queueModelFor', () => {
  it('finds the host model a gateway model is routed to', () => {
    const queue = { models: [hostModel({ model: 'a', gateway_models: ['x', 'm'] })] } as ModelQueue;
    expect(queueModelFor(queue, 'm')?.model).toBe('a');
    expect(queueModelFor(queue, 'other')).toBeNull();
    expect(queueModelFor(null, 'm')).toBeNull();
  });
});

describe('modelLiveState', () => {
  it('says a model with a batch limit of 0 is stopped while requests wait', () => {
    const state = modelLiveState(
      model({ ready: 3, effective_concurrency: 0, max_concurrency: 0, lab_paused: true }),
      health(),
    );
    expect(state).toEqual({
      kind: 'stopped',
      label: 'Stopped',
      detail: 'Its batch limit is 0 (Settings → Batch concurrency)',
      tone: 'blocked',
      link: { href: '/dashboard/admin/settings?tab=batches', label: 'Batch concurrency' },
    });
    // With nothing that would start, a limit of 0 stops nothing.
    expect(modelLiveState(model({ paused: 2, effective_concurrency: 0 }), health()).kind).toBe(
      'owner_paused',
    );
  });

  it('says a lab-only model waits for its lab machines while they are off', () => {
    expect(modelLiveState(model({ backing_off: 2, lab_paused: true }), health())).toEqual({
      kind: 'lab_off',
      label: 'Waiting for lab machines',
      detail:
        'It runs batch work only on lab machines, and every one that serves it is switched off for batch work',
      tone: 'blocked',
      link: { href: '/dashboard/admin/batches/lab', label: 'Lab machines' },
    });
    expect(modelLiveState(model({ running: 1, lab_paused: true }), health()).kind).toBe('running');
  });

  it('says how long a model has waited for its GPU, where its job stands and when it checks again', () => {
    const state = modelLiveState(
      model({ model_id: 'gemma', backing_off: 1192 }),
      health({
        this_worker: worker({
          models_waiting_for_capacity: [{ model_id: 'gemma', since: NOW - 2 * HOUR }],
          model_holds: [{ model_id: 'gemma', reason: 'queued', until: NOW + 2 * MIN }],
          probing: ['gemma'],
        }),
      }),
      hostModel({
        state: 'queued',
        jobs: [job({ reason: 'Priority' })],
        gateway_models: ['gemma'],
      }),
    );
    expect(state.kind).toBe('gpu_wait');
    expect(state.label).toBe('Waiting for a GPU');
    expect(state.detail).toBe(
      'Its GPU job is waiting for a node (behind higher-priority jobs). Waiting for 2 h. Checks again in 2 min.',
    );
    expect(state.tone).toBe('waiting');
    expect(state.since).toBe(NOW - 2 * HOUR);
    expect(state.next).toBe(NOW + 2 * MIN);
    expect(state.help).toMatch(/without failing or being charged/);
    // Not only an on-demand model waits for a GPU: a lab machine's engine may be down too.
    expect(state.help).toMatch(/on-demand GPU job .* or a lab machine’s batch engine/);
    // Its GPU job is on Models, where the state shows: nowhere else to go.
    expect(state.link).toBeUndefined();
  });

  it('says a model it probes is being checked with one request', () => {
    const probing = (queueModel?: ModelQueueModel) =>
      modelLiveState(
        model({ running: 1, ready: 40 }),
        health({ this_worker: worker({ probing: ['m'] }) }),
        queueModel,
      );
    expect(probing().detail).toBe(
      'Its GPU host has not started it yet. Checking whether it is up.',
    );
    expect(
      probing(
        hostModel({
          state: 'loading',
          startup_estimate_seconds: 10 * MIN,
          jobs: [job({ state: 'RUNNING', started_at: NOW - 5 * MIN })],
        }),
      ).detail,
    ).toBe('Its GPU job is starting; ready in about 5 min. Checking whether it is up.');
    expect(probing(hostModel({ state: 'serving' })).detail).toBe(
      'Its GPU job now serves; requests start once a check succeeds. Checking whether it is up.',
    );
    expect(probing(hostModel()).detail).toBe(
      'Its GPU host has no job for it yet. Checking whether it is up.',
    );
  });

  it('says a model waits for its GPU on the capacity wait alone, and on a queued hold alone', () => {
    const waiting = modelLiveState(
      model({ ready: 1 }),
      health({
        this_worker: worker({
          models_waiting_for_capacity: [{ model_id: 'm', since: NOW - 40 * MIN }],
        }),
      }),
    );
    expect(waiting.detail).toBe('Its GPU host has not started it yet. Waiting for 40 min.');
    expect(waiting.next).toBeUndefined();
    const held = modelLiveState(
      model({ ready: 1 }),
      health({
        this_worker: worker({
          model_holds: [{ model_id: 'm', reason: 'queued', until: NOW + 30 }],
        }),
      }),
    );
    expect(held.detail).toBe('Its GPU host has not started it yet. Checks again in 30 s.');
    expect(held.since).toBeUndefined();
  });

  it('reads a gateway that reports no probing', () => {
    const old = worker();
    delete old.probing;
    expect(modelLiveState(model({ ready: 1 }), health({ this_worker: old })).kind).toBe('starting');
  });

  it('says how many errors in a row paused a model, and when it tries again', () => {
    const paused = (until: number) =>
      modelLiveState(
        model({ ready: 3 }),
        health({
          this_worker: worker({ model_holds: [{ model_id: 'm', reason: 'failures', until }] }),
        }),
      );
    expect(paused(NOW + 2 * MIN)).toMatchObject({
      kind: 'error_pause',
      label: 'Paused after errors',
      detail: '5 errors in a row; tries again in 2 min',
      tone: 'blocked',
      next: NOW + 2 * MIN,
      link: {
        href: '/dashboard/admin/batches/requests?model=m&outcome=errors',
        label: 'See the errors',
      },
    });
    // A snapshot older than the pause says "soon", never a time gone by.
    expect(paused(NOW - 5).detail).toBe('5 errors in a row; tries again soon');
  });

  it('says a model paused after errors that follow a GPU wait is paused, not waiting', () => {
    // A failing probe leaves the capacity wait and the probe noted: only a
    // success clears them. The errors hold the model, and are what to look at.
    const snapshot = health({
      models: [model({ backing_off: 30 })],
      this_worker: worker({
        model_holds: [{ model_id: 'm', reason: 'failures', until: NOW + 2 * MIN }],
        models_waiting_for_capacity: [{ model_id: 'm', since: NOW - 40 * MIN }],
        probing: ['m'],
      }),
    });
    const state = modelLiveState(
      model({ backing_off: 30 }),
      snapshot,
      hostModel({ state: 'serving' }),
    );
    expect(state).toMatchObject({
      kind: 'error_pause',
      label: 'Paused after errors',
      detail: '5 errors in a row after 40 min waiting for a GPU; tries again in 2 min',
      tone: 'blocked',
      next: NOW + 2 * MIN,
      link: {
        href: '/dashboard/admin/batches/requests?model=m&outcome=errors',
        label: 'See the errors',
      },
    });
    expect(
      batchLiveState(batch({ activity: activity({ queued: 30, deferred: 30 }) }), snapshot, NOW),
    ).toMatchObject({
      label: 'Paused after errors',
      tone: 'blocked',
      detail: 'm: 5 errors in a row; tries again in 2 min',
    });
  });

  it('says a model runs when it runs more than the one probe, whatever this process waits for', () => {
    // Another gateway process served the probe and claimed the cap; this one
    // still waits for a probe slot the deployment-wide count never frees.
    const elsewhere = health({
      this_worker: worker({
        models_waiting_for_capacity: [{ model_id: 'm', since: NOW - 2 * HOUR }],
        probing: ['m'],
      }),
    });
    expect(modelLiveState(model({ running: 40, ready: 5 }), elsewhere)).toMatchObject({
      kind: 'running',
      detail: '40 of 64 batch slots in use, 5 requests waiting',
    });
    // The probe itself, or nothing, running is still the wait.
    expect(modelLiveState(model({ running: 1, ready: 5 }), elsewhere).kind).toBe('gpu_wait');
    expect(modelLiveState(model({ ready: 5 }), elsewhere).kind).toBe('gpu_wait');
    // A queued hold of this process is a wait however much runs.
    expect(
      modelLiveState(
        model({ running: 40 }),
        health({
          this_worker: worker({
            model_holds: [{ model_id: 'm', reason: 'queued', until: NOW + MIN }],
          }),
        }),
      ).kind,
    ).toBe('gpu_wait');
  });

  describe('a model with lab routes waiting for a GPU', () => {
    const labWait = (queueModel?: ModelQueueModel) =>
      modelLiveState(
        model({ ready: 20, lab_routes: true }),
        health({
          this_worker: worker({
            models_waiting_for_capacity: [{ model_id: 'm', since: NOW - 12 * MIN }],
            model_holds: [{ model_id: 'm', reason: 'queued', until: NOW + 2 * MIN }],
          }),
        }),
        queueModel,
      );

    it('says no GPU runs it, links to Lab machines, and explains lab machines', () => {
      const state = labWait();
      expect(state).toMatchObject({
        kind: 'gpu_wait',
        label: 'Waiting for a GPU',
        detail:
          'No GPU runs it now (its lab machine’s batch engine is stopped or starting). Waiting for 12 min. Checks again in 2 min.',
        link: { href: '/dashboard/admin/batches/lab', label: 'Lab machines' },
      });
      expect(state.help).toBe(
        'A lab machine’s batch engine stops whenever its owners need its GPUs. Its requests wait without failing or being charged, and start once the engine is up again.',
      );
    });

    it('names both upstreams when it has a GPU job too, since either may have queued it', () => {
      const pending = labWait(hostModel({ state: 'queued', jobs: [job({ reason: 'Priority' })] }));
      expect(pending.detail).toBe(
        'Its GPU job is waiting for a node (behind higher-priority jobs), or its lab machine’s batch engine is not running. Waiting for 12 min. Checks again in 2 min.',
      );
      expect(pending.link).toEqual({ href: '/dashboard/admin/batches/lab', label: 'Lab machines' });
      expect(pending.help).toMatch(/on-demand GPU job .* or a lab machine’s batch engine/);
      expect(
        labWait(
          hostModel({
            state: 'loading',
            startup_estimate_seconds: 10 * MIN,
            jobs: [job({ state: 'RUNNING', started_at: NOW - 4 * MIN })],
          }),
        ).detail,
      ).toBe(
        'Its GPU job is starting (ready in about 6 min), or its lab machine’s batch engine is not running. Waiting for 12 min. Checks again in 2 min.',
      );
      expect(labWait(hostModel({ state: 'serving' })).detail).toBe(
        'Its GPU job now serves; its lab machine’s batch engine may not be running. Waiting for 12 min. Checks again in 2 min.',
      );
    });

    it('words a batch waiting on it without blaming a GPU host, and links to Lab machines', () => {
      const snapshot = health({
        models: [model({ model_id: 'alia', ready: 20, lab_routes: true })],
        this_worker: worker({
          models_waiting_for_capacity: [{ model_id: 'alia', since: NOW - 12 * MIN }],
          model_holds: [{ model_id: 'alia', reason: 'queued', until: NOW + 2 * MIN }],
        }),
      });
      expect(batchLiveState(batch({ models: ['alia'] }), snapshot, NOW)).toMatchObject({
        label: 'Waiting for a GPU',
        detail: 'alia: no GPU runs it yet · for 12 min',
        link: { href: '/dashboard/admin/batches/lab', label: 'Lab machines' },
      });
    });
  });

  it('ignores what the worker holds for other models', () => {
    const state = modelLiveState(
      model({ ready: 1 }),
      health({
        this_worker: worker({
          model_holds: [{ model_id: 'other', reason: 'failures', until: NOW + 60 }],
          models_waiting_for_capacity: [{ model_id: 'other', since: NOW - 60 }],
          probing: ['other'],
        }),
      }),
    );
    expect(state.kind).toBe('starting');
  });

  it('counts the batch slots in use and the requests waiting while a model runs', () => {
    expect(modelLiveState(model({ running: 8, ready: 1192, room: 0 }), health())).toEqual({
      kind: 'running',
      label: 'Running',
      detail: '8 of 64 batch slots in use, 1,192 requests waiting',
      tone: 'running',
    });
    expect(modelLiveState(model({ running: 8, ready: 1 }), health()).detail).toBe(
      '8 of 64 batch slots in use, 1 request waiting',
    );
    expect(modelLiveState(model({ running: 8, backing_off: 3 }), health()).detail).toBe(
      '8 of 64 batch slots in use',
    );
  });

  it('says requests wait for a free slot when interactive traffic takes every one', () => {
    const full = modelLiveState(
      model({ ready: 5, room: 0, interactive: 60 }),
      health({ interactive_reserve: 4 }),
    );
    expect(full).toEqual({
      kind: 'full',
      label: 'Waiting for a free slot',
      detail:
        'Interactive traffic takes its 64 batch slots: 60 interactive requests in flight + 4 kept free for interactive traffic',
      help: 'Batch work gives way to interactive traffic and keeps 4 slots free for it.',
      tone: 'waiting',
    });
    expect(modelLiveState(model({ ready: 5, room: 0, interactive: 70 }), health()).detail).toBe(
      'Interactive traffic takes its 64 batch slots: 70 interactive requests in flight',
    );
    const noYield = modelLiveState(
      model({ ready: 5, room: 0, interactive: 60 }),
      health({ yield_to_interactive: false, interactive_reserve: 4 }),
    );
    expect(noYield.detail).toBe('All 64 batch slots are in use');
    expect(noYield.help).toBeUndefined();
  });

  it('says a model whose interactive reserve is at least its batch limit is stopped', () => {
    const reserved = (overrides: Partial<BatchHealthModel>, reserve: number) =>
      modelLiveState(
        model({ effective_concurrency: 2, room: 0, ...overrides }),
        health({ interactive_reserve: reserve }),
      );
    expect(reserved({ ready: 3 }, 2)).toEqual({
      kind: 'reserved',
      label: 'Stopped',
      detail:
        'The interactive reserve (2 slots) is at least its batch limit (2), so no batch slot is ever free',
      help: 'Batch work keeps the interactive reserve free on every model. Lower it, or raise this model’s batch limit, under Settings → Batches.',
      tone: 'blocked',
      link: { href: '/dashboard/admin/settings?tab=batches', label: 'Batch settings' },
    });
    expect(reserved({ backing_off: 3 }, 5).kind).toBe('reserved');
    // Below the limit, the reserve only narrows it.
    expect(reserved({ ready: 3, interactive: 1 }, 1).kind).toBe('full');
    // Nothing waiting, nothing to stop; and without yielding, no reserve is kept.
    expect(reserved({ held: 3 }, 2).kind).toBe('held');
    expect(
      modelLiveState(
        model({ effective_concurrency: 2, ready: 3, room: 2 }),
        health({ interactive_reserve: 2, yield_to_interactive: false }),
      ).kind,
    ).toBe('starting');
  });

  it('says when requests retry after errors, and when they only wait to try again', () => {
    expect(
      modelLiveState(model({ backing_off: 3, retrying: 2, next_retry_at: NOW + 40 }), health()),
    ).toEqual({
      kind: 'retrying',
      label: 'Retrying after errors',
      detail: 'next try in 40 s',
      tone: 'waiting',
      next: NOW + 40,
    });
    const waiting = modelLiveState(model({ backing_off: 3 }), health());
    expect(waiting.label).toBe('Waiting to try again');
    expect(waiting.detail).toBeUndefined();
  });

  it('says requests are paused for their owners when nothing else waits', () => {
    expect(modelLiveState(model({ paused: 3, held: 1 }), health())).toEqual({
      kind: 'owner_paused',
      label: 'Paused for its owners',
      detail:
        '3 requests in batches paused for their owners (a spent quota or budget, their plan or a suspended organization)',
      tone: 'neutral',
    });
    expect(modelLiveState(model({ paused: 1 }), health()).detail).toBe(
      '1 request in a batch paused for its owner (a spent quota or budget, their plan or a suspended organization)',
    );
  });

  it('names the pause reason when every paused batch has the same one', () => {
    const pausedFor = (...reasons: string[]) =>
      modelLiveState(
        model({ paused: 380 }),
        health({
          paused: reasons.map((reason) => ({ reason, batches: 1, users: 1, until: null })),
        }),
      ).detail;
    expect(pausedFor('quota')).toBe(
      '380 requests in batches paused for their owners: daily quota spent',
    );
    expect(pausedFor('role')).toBe(
      '380 requests in batches paused for their owners: plan no longer includes Batch',
    );
    expect(pausedFor('key_budget')).toBe(
      '380 requests in batches paused for their owners: API key budget spent',
    );
    expect(pausedFor('quota', 'organization_suspended')).toMatch(/\(a spent quota or budget, /);
    expect(pausedFor('other')).toMatch(/\(a spent quota or budget, /);
  });

  it('says ready requests with room start at the next claim, within each plan’s limit', () => {
    expect(
      modelLiveState(model({ ready: 4, room: 60, paused: 2, backing_off: 1 }), health()),
    ).toEqual({
      kind: 'starting',
      label: 'Starting',
      detail:
        'Requests start at the next claim, except those of owners the worker holds at their plan’s or project’s limit, or their budget',
      help: 'Each gateway process runs at most an owner’s plan quota of their batch requests at a time (free 8), or their project’s cap when it is lower.',
      tone: 'waiting',
    });
    expect(
      modelLiveState(model({ ready: 4 }), health({ role_concurrency: { free: 0 } })).help,
    ).toBeUndefined();
  });

  it('says requests left by a stopped worker restart', () => {
    expect(modelLiveState(model({ stalled: 2, held: 1 }), health())).toEqual({
      kind: 'restarting',
      label: 'Restarting',
      detail: '2 requests were left by a stopped process; they restart automatically',
      tone: 'waiting',
    });
    expect(modelLiveState(model({ stalled: 1 }), health()).detail).toBe(
      '1 request was left by a stopped process; it restarts automatically',
    );
  });

  it('says requests in batches that take no claims are not runnable', () => {
    expect(modelLiveState(model({ held: 3 }), health())).toEqual({
      kind: 'held',
      label: 'Not runnable',
      detail: 'In batches being prepared, cancelled or past their window',
      tone: 'neutral',
    });
  });

  it('says a model with nothing to do is idle', () => {
    expect(modelLiveState(model(), health())).toEqual({
      kind: 'idle',
      label: 'Idle',
      tone: 'neutral',
    });
  });

  it('reads a snapshot without a worker', () => {
    expect(modelLiveState(model({ ready: 2 }), health({ this_worker: null })).kind).toBe(
      'starting',
    );
  });
});

describe('batchLiveState', () => {
  const healthWith = (
    row: Partial<BatchHealthModel>,
    snapshot: Partial<BatchWorkerSnapshot> = {},
  ) => health({ models: [model(row)], this_worker: worker(snapshot) });

  describe('a finished batch', () => {
    it('says it completed, and how many of its requests failed', () => {
      expect(
        batchLiveState(
          batch({
            status: 'completed',
            request_counts: { total: 5, completed: 5, failed: 0 },
            activity: null,
          }),
          null,
          NOW,
        ),
      ).toEqual({
        kind: 'completed',
        label: 'Completed',
        tone: 'neutral',
        finished: true,
        group: 'other',
      });
      expect(
        batchLiveState(
          batch({
            status: 'completed',
            request_counts: { total: 5000, completed: 4997, failed: 3 },
          }),
          null,
          NOW,
        ),
      ).toEqual({
        kind: 'completed_with_failures',
        label: 'Completed with failures',
        detail: '3 of 5,000 requests failed',
        tone: 'blocked',
        finished: true,
        group: 'other',
      });
      expect(
        batchLiveState(
          batch({ status: 'completed', request_counts: { total: 1, completed: 0, failed: 1 } }),
          null,
          NOW,
        ).detail,
      ).toBe('1 of 1 request failed');
    });

    it('says why it failed: its error, else the first error in its file', () => {
      const failed = (overrides: Partial<ConsoleBatch>) =>
        batchLiveState(batch({ status: 'failed', ...overrides }), null, NOW);
      expect(failed({ error: { code: 'x', message: 'Upstream refused the model' } })).toMatchObject(
        {
          kind: 'failed',
          label: 'Failed',
          detail: 'Upstream refused the model',
          tone: 'blocked',
          finished: true,
        },
      );
      expect(
        failed({ validation_error: { data: [{ code: 'a' }, { message: 'Bad JSON', line: 3 }] } })
          .detail,
      ).toBe('Line 3: Bad JSON');
      expect(
        failed({ validation_error: { data: [{ message: 'Empty file', line: null }] } }).detail,
      ).toBe('Empty file');
      expect(failed({}).detail).toBeUndefined();
    });

    it('says how many requests an expired batch did not run', () => {
      expect(batchLiveState(batch({ status: 'expired', expired: 12 }), null, NOW)).toMatchObject({
        kind: 'expired',
        label: 'Expired',
        detail: 'Its window closed with 12 requests not run',
        tone: 'blocked',
        finished: true,
      });
      expect(batchLiveState(batch({ status: 'expired' }), null, NOW).detail).toBe(
        'Its window closed',
      );
    });

    it('says it was cancelled', () => {
      expect(batchLiveState(batch({ status: 'cancelled', cancelled: 4 }), null, NOW)).toEqual({
        kind: 'cancelled',
        label: 'Cancelled',
        tone: 'neutral',
        finished: true,
        group: 'other',
      });
    });
  });

  it('says a file batch is being checked, and a finishing one writes its results', () => {
    expect(
      batchLiveState(batch({ status: 'validating', phase: 'validating' }), null, NOW),
    ).toMatchObject({
      kind: 'checking_file',
      label: 'Checking its file',
      group: 'waiting',
      finished: false,
    });
    expect(
      batchLiveState(batch({ status: 'finalizing', phase: 'sealing' }), null, NOW),
    ).toMatchObject({
      kind: 'writing_results',
      label: 'Writing results',
      tone: 'running',
      group: 'running',
    });
  });

  it('says how many requests a cancelling batch still runs', () => {
    expect(
      batchLiveState(
        batch({ status: 'cancelling', activity: activity({ running: 2 }) }),
        null,
        NOW,
      ),
    ).toMatchObject({
      kind: 'cancelling',
      label: 'Cancelling',
      detail: '2 requests still running',
      tone: 'neutral',
      group: 'other',
    });
    expect(
      batchLiveState(batch({ status: 'cancelling', activity: activity() }), null, NOW).detail,
    ).toBeUndefined();
  });

  it('says why a batch is paused and when it is checked again, before what it runs', () => {
    const paused = (reason: string | null) =>
      batchLiveState(
        batch({
          paused_until: NOW + 2 * HOUR,
          paused_reason: reason,
          activity: activity({ running: 3, queued: 9 }),
        }),
        null,
        NOW,
      );
    expect(paused('quota')).toEqual({
      kind: 'paused',
      label: 'Paused',
      detail: 'Daily quota spent; checked again in 2 h',
      tone: 'neutral',
      finished: false,
      group: 'paused',
      next: NOW + 2 * HOUR,
    });
    expect(paused('key_budget').detail).toBe('API key budget spent; checked again in 2 h');
    expect(paused(null).detail).toBe('Checked again in 2 h');
    // A pause that has run out no longer counts.
    expect(
      batchLiveState(
        batch({
          paused_until: NOW - 1,
          paused_reason: 'quota',
          activity: activity({ running: 1 }),
        }),
        null,
        NOW,
      ).kind,
    ).toBe('running');
  });

  it('says only "In progress" when the gateway reports no activity', () => {
    for (const old of [undefined, null]) {
      expect(batchLiveState(batch({ activity: old }), health(), NOW)).toEqual({
        kind: 'in_progress',
        label: 'In progress',
        tone: 'neutral',
        finished: false,
        group: 'other',
      });
    }
  });

  it('counts the requests a running batch runs now and those waiting', () => {
    expect(
      batchLiveState(batch({ activity: activity({ running: 8, queued: 1192 }) }), null, NOW),
    ).toEqual({
      kind: 'running',
      label: 'Running',
      detail: '8 requests running now, 1,192 waiting',
      tone: 'running',
      finished: false,
      group: 'running',
    });
    expect(batchLiveState(batch({ activity: activity({ running: 1 }) }), null, NOW).detail).toBe(
      '1 request running now',
    );
  });

  it('says requests left by a stopped worker restart', () => {
    expect(
      batchLiveState(batch({ activity: activity({ stalled: 1, queued: 4 }) }), null, NOW),
    ).toMatchObject({
      kind: 'restarting',
      label: 'Restarting',
      detail: '1 request was left by a stopped process; it restarts automatically',
      tone: 'waiting',
      group: 'waiting',
    });
  });

  it('says an open batch with no open request is finishing', () => {
    expect(batchLiveState(batch({ activity: activity() }), null, NOW)).toMatchObject({
      kind: 'finishing',
      label: 'Finishing',
      group: 'running',
    });
  });

  describe('a waiting batch', () => {
    it('names its model and how long it has waited for a GPU', () => {
      const state = batchLiveState(
        batch({ models: ['gemma-3-4b'], activity: activity({ queued: 10, deferred: 10 }) }),
        health({
          models: [model({ model_id: 'gemma-3-4b', backing_off: 10 })],
          this_worker: worker({
            models_waiting_for_capacity: [{ model_id: 'gemma-3-4b', since: NOW - 2 * HOUR }],
            model_holds: [{ model_id: 'gemma-3-4b', reason: 'queued', until: NOW + 3 * MIN }],
          }),
        }),
        NOW,
      );
      expect(state).toMatchObject({
        kind: 'waiting',
        label: 'Waiting for a GPU',
        detail: 'gemma-3-4b: its GPU host has not started it yet · for 2 h',
        tone: 'waiting',
        group: 'waiting',
        finished: false,
        model: 'gemma-3-4b',
        next: NOW + 3 * MIN,
      });
      expect(state.modelState?.kind).toBe('gpu_wait');
      expect(state.help).toMatch(/without failing or being charged/);
    });

    it('says what blocks its model, with the place to fix it', () => {
      const waiting = (row: Partial<BatchHealthModel>, snapshot?: Partial<BatchWorkerSnapshot>) =>
        batchLiveState(batch(), healthWith({ ready: 10, ...row }, snapshot), NOW);
      expect(waiting({ effective_concurrency: 0 })).toMatchObject({
        label: 'Stopped',
        detail: 'm: its batch limit is 0 (Settings → Batch concurrency)',
        tone: 'blocked',
        link: { href: '/dashboard/admin/settings?tab=batches' },
      });
      expect(waiting({ lab_paused: true })).toMatchObject({
        label: 'Waiting for lab machines',
        detail: 'm: every lab machine that serves it is switched off for batch work',
        tone: 'blocked',
        link: { href: '/dashboard/admin/batches/lab' },
      });
      expect(
        waiting({}, { model_holds: [{ model_id: 'm', reason: 'failures', until: NOW + 2 * MIN }] }),
      ).toMatchObject({
        label: 'Paused after errors',
        detail: 'm: 5 errors in a row; tries again in 2 min',
        tone: 'blocked',
        next: NOW + 2 * MIN,
        // The model's errors in every batch: its errors in a row count them all,
        // so this batch's own may be none of them.
        link: {
          href: '/dashboard/admin/batches/requests?model=m&outcome=errors',
          label: 'See the errors',
        },
      });
      expect(waiting({}, { probing: ['m'] }).detail).toBe('m: its GPU host has not started it yet');
    });

    it('says what its GPU job does when the page read the GPU host', () => {
      const snapshot = health({
        models: [model({ model_id: 'gemma', backing_off: 800 })],
        this_worker: worker({
          models_waiting_for_capacity: [{ model_id: 'gemma', since: NOW - 2 * HOUR - 9 * MIN }],
          model_holds: [{ model_id: 'gemma', reason: 'queued', until: NOW + 2 * MIN }],
        }),
      });
      const withQueue = (host: ModelQueueModel) =>
        batchLiveState(batch({ models: ['gemma'] }), snapshot, NOW, {
          queue: { models: [host] } as ModelQueue,
        }).detail;
      expect(
        withQueue(
          hostModel({
            state: 'queued',
            jobs: [job({ reason: 'Priority' })],
            gateway_models: ['gemma'],
          }),
        ),
      ).toBe('gemma: its GPU job is waiting for a node · for 2 h 9 min');
      expect(
        withQueue(
          hostModel({
            state: 'loading',
            startup_estimate_seconds: 10 * MIN,
            jobs: [job({ state: 'RUNNING', started_at: NOW - 4 * MIN })],
            gateway_models: ['gemma'],
          }),
        ),
      ).toBe('gemma: its GPU job is starting · for 2 h 9 min');
      // A job that serves now has not waited all that time.
      expect(withQueue(hostModel({ state: 'serving', gateway_models: ['gemma'] }))).toBe(
        'gemma: its GPU job now serves; requests start once a check succeeds',
      );
    });

    it('says the interactive reserve stops its model', () => {
      expect(
        batchLiveState(
          batch(),
          health({
            interactive_reserve: 2,
            models: [model({ ready: 10, effective_concurrency: 2, room: 0 })],
          }),
          NOW,
        ),
      ).toMatchObject({
        label: 'Stopped',
        detail: 'm: the interactive reserve (2) is at least its batch limit (2)',
        tone: 'blocked',
      });
    });

    describe('with several models', () => {
      // deepseek runs other users' work with room to spare; gemma waits for its GPU.
      const snapshot = health({
        models: [
          model({ model_id: 'deepseek', running: 30, ready: 5000 }),
          model({ model_id: 'gemma', backing_off: 800 }),
        ],
        this_worker: worker({
          models_waiting_for_capacity: [{ model_id: 'gemma', since: NOW - 2 * HOUR }],
          model_holds: [{ model_id: 'gemma', reason: 'queued', until: NOW + 2 * MIN }],
        }),
      });
      const eval_ = (models: BatchActivity['models']) =>
        batchLiveState(
          batch({
            models: ['deepseek', 'gemma'],
            activity: activity({ queued: 200, models }),
          }),
          snapshot,
          NOW,
        );

      it('says what blocks one of its models, however much waits on the others', () => {
        for (const counts of [undefined, { gemma: { queued: 200, deferred: 0 } }]) {
          expect(eval_(counts)).toMatchObject({
            label: 'Waiting for a GPU',
            detail: 'gemma: its GPU host has not started it yet · for 2 h',
            model: 'gemma',
          });
        }
      });

      it('never names a model it has no request waiting on', () => {
        // Its gemma requests are done: deepseek's free slots are what it waits for.
        expect(eval_({ deepseek: { queued: 200, deferred: 0 } })).toMatchObject({
          label: 'Waiting to start',
          detail: 'deepseek: has free batch slots; its requests start at the next claim',
          model: 'deepseek',
        });
        // Nor a model paused after errors that it has nothing left on.
        const errors = health({
          models: [model({ model_id: 'a', ready: 3 }), model({ model_id: 'b', ready: 3 })],
          this_worker: worker({
            model_holds: [{ model_id: 'a', reason: 'failures', until: NOW + MIN }],
          }),
        });
        const state = batchLiveState(
          batch({
            models: ['a', 'b'],
            activity: activity({ queued: 3, models: { b: { queued: 3, deferred: 0 } } }),
          }),
          errors,
          NOW,
        );
        expect(state.model).toBe('b');
        expect(state.label).not.toBe('Paused after errors');
      });

      it('names the blocked model with the most of its requests, and counts the others', () => {
        const blocked = health({
          models: [
            model({ model_id: 'a', ready: 9, lab_paused: true }),
            model({ model_id: 'b', ready: 9, effective_concurrency: 0 }),
            model({ model_id: 'c', ready: 9 }),
          ],
        });
        const state = (models: BatchActivity['models']) =>
          batchLiveState(
            batch({ models: ['a', 'b', 'c'], activity: activity({ queued: 30, models }) }),
            blocked,
            NOW,
          );
        expect(
          state({
            a: { queued: 5, deferred: 0 },
            b: { queued: 20, deferred: 0 },
            c: { queued: 5, deferred: 0 },
          }),
        ).toMatchObject({
          label: 'Stopped',
          detail:
            'b: its batch limit is 0 (Settings → Batch concurrency); 1 other model is blocked too',
          model: 'b',
        });
        // On a tie, or with no count by model, the first of the batch's own.
        expect(state(undefined).model).toBe('a');
      });

      it('speaks for the model with the most of its requests, else the first', () => {
        const twoModels = (models: BatchActivity['models']) =>
          batchLiveState(
            batch({ models: ['a', 'b'], activity: activity({ queued: 10, models }) }),
            health({
              models: [model({ model_id: 'b', ready: 10 }), model({ model_id: 'a', ready: 1 })],
            }),
            NOW,
          ).model;
        expect(twoModels({ a: { queued: 2, deferred: 0 }, b: { queued: 8, deferred: 0 } })).toBe(
          'b',
        );
        expect(twoModels({ a: { queued: 8, deferred: 0 }, b: { queued: 2, deferred: 0 } })).toBe(
          'a',
        );
        // Not by what waits on the models across the deployment.
        expect(twoModels(undefined)).toBe('a');
      });
    });

    it('says its requests retry when every one waits out a delay', () => {
      const retrying = (row: BatchHealth | null, next: number | null) =>
        batchLiveState(
          batch({ activity: activity({ queued: 4, deferred: 4, next_attempt_at: next }) }),
          row,
          NOW,
        );
      expect(retrying(null, NOW + 40)).toMatchObject({
        kind: 'waiting',
        label: 'Retrying',
        detail: 'next try in 40 s',
        tone: 'waiting',
        next: NOW + 40,
      });
      expect(retrying(null, null).detail).toBeUndefined();
      // Its own delay says more than a model that runs other batches' requests.
      expect(retrying(healthWith({ running: 3, ready: 2 }), NOW + 40).label).toBe('Retrying');
    });

    it('says it waits for a free slot when its model has none', () => {
      expect(
        batchLiveState(batch(), healthWith({ running: 64, ready: 10, room: 0 }), NOW),
      ).toMatchObject({
        kind: 'waiting',
        label: 'Waiting for a free slot',
        detail: 'm: all 64 batch slots are in use',
        tone: 'waiting',
        model: 'm',
      });
      // With nothing of the model running, interactive traffic takes the slots.
      const interactive = (reserve: number) =>
        batchLiveState(
          batch(),
          health({
            interactive_reserve: reserve,
            models: [model({ ready: 10, room: 0, interactive: 64 - reserve })],
          }),
          NOW,
        ).detail;
      expect(interactive(0)).toBe('m: interactive traffic takes all 64 batch slots');
      expect(interactive(4)).toBe(
        'm: interactive traffic takes all 64 batch slots, 4 of them kept free for it',
      );
    });

    it('says why the worker holds its owner, in the worker’s own numbers', () => {
      // Batch B's 500 gemma requests stay ready while the worker holds Alice.
      const b = batch({
        id: 'b',
        user_id: 'alice',
        models: ['gemma'],
        activity: activity({ queued: 500 }),
      });
      const held = (hold: Partial<BatchOwnerHold>) =>
        health({
          models: [model({ model_id: 'gemma', ready: 500, room: 64 })],
          this_worker: worker({
            owner_holds: [{ user_id: 'alice', reason: 'plan', running: 8, limit: 8, ...hold }],
          }),
        });
      const state = batchLiveState(b, held({}), NOW);
      expect(state).toMatchObject({
        kind: 'waiting',
        label: 'Waiting for its owner’s limit',
        detail:
          'Its owner runs 8 batch requests in this gateway process, as many as their plan allows (8); this batch starts as those end',
        help: 'Each gateway process runs at most an owner’s plan quota of their batch requests at a time (free 8), or their project’s cap when it is lower. A project’s slots are shared with its interactive requests.',
        tone: 'waiting',
        group: 'waiting',
        model: 'gemma',
      });
      expect(state.modelState?.kind).toBe('starting');
      expect(batchLiveState(b, held({ reason: 'project', running: 2, limit: 2 }), NOW).detail).toBe(
        'Its owner runs 2 batch requests in this gateway process, as many as their project allows (2); this batch starts as those end',
      );
      expect(
        batchLiveState(b, held({ reason: 'project_busy', running: 0, limit: 4 }), NOW).detail,
      ).toBe(
        'Its owner’s project has no request slot free (it allows 4 at once): its interactive requests and other members use them; this batch starts as one frees',
      );
      expect(
        batchLiveState(b, held({ reason: 'project_busy', running: 3, limit: 4 }), NOW).detail,
      ).toBe(
        'Its owner’s project has no request slot free (it allows 4 at once): its owner runs 3 batch requests in this gateway process, and its interactive requests and other members take the rest; this batch starts as one frees',
      );
      expect(
        batchLiveState(b, held({ reason: 'spend', running: 3, limit: null }), NOW),
      ).toMatchObject({
        label: 'Waiting for its owner’s budget',
        detail:
          'What its owner’s running requests may still cost fills their quota or budget; this batch starts as those end',
      });
      // Not held, it waits to start, however much its owner runs elsewhere.
      expect(batchLiveState(b, held({ user_id: 'bob' }), NOW).label).toBe('Waiting to start');
      // A gateway that does not say whom it holds says nothing of the owner.
      const older = health({
        models: [model({ model_id: 'gemma', ready: 500, room: 64 })],
        this_worker: worker({ owner_holds: undefined }),
      });
      expect(batchLiveState(b, older, NOW).label).toBe('Waiting to start');
      // A batch with no owner id is never taken for a held owner's.
      expect(batchLiveState({ ...b, user_id: null }, held({}), NOW).label).toBe('Waiting to start');
      // Its model's block, or its own delay, comes first.
      expect(
        batchLiveState(
          b,
          {
            ...held({}),
            models: [model({ model_id: 'gemma', ready: 500, lab_paused: true })],
          },
          NOW,
        ).label,
      ).toBe('Waiting for lab machines');
      expect(
        batchLiveState({ ...b, activity: activity({ queued: 500, deferred: 500 }) }, held({}), NOW)
          .label,
      ).toBe('Retrying');
    });

    it('says it waits to start when its model has room', () => {
      expect(batchLiveState(batch(), healthWith({ ready: 10, room: 60 }), NOW)).toMatchObject({
        label: 'Waiting to start',
        detail: 'm: has free batch slots; its requests start at the next claim',
        model: 'm',
      });
      // A batch that never started waits the same way.
      expect(
        batchLiveState(
          batch({ status: 'validating', phase: 'runnable' }),
          healthWith({ ready: 10 }),
          NOW,
        ).label,
      ).toBe('Waiting to start');
    });

    it('says only that it waits to start when its model is unknown', () => {
      for (const known of [null, health()]) {
        expect(batchLiveState(batch(), known, NOW)).toEqual({
          kind: 'waiting',
          label: 'Waiting to start',
          tone: 'waiting',
          finished: false,
          group: 'waiting',
        });
      }
    });
  });
});

describe('batchProblems', () => {
  it('reports nothing while batch work can run', () => {
    expect(batchProblems(health({ models: [model({ running: 3, ready: 2 })] }))).toEqual([]);
  });

  it('says when batch processing is off, and where to turn it on', () => {
    expect(batchProblems(health({ enabled: false }))).toEqual([
      {
        kind: 'disabled',
        tone: 'warning',
        text: 'Batch processing is off. No batch request starts, and the batch API answers 404. Turn it on in Settings.',
        link: {
          href: '/dashboard/admin/settings?tab=batches#BATCH_ENABLED',
          label: 'Open Settings',
        },
      },
    ]);
  });

  it('says when no batch worker runs', () => {
    const text =
      'The batch worker is not running, so no batch request starts. Check the gateway log.';
    expect(batchProblems(health({ this_worker: null, workers: [] }))).toEqual([
      { kind: 'no_worker', tone: 'error', text },
    ]);
    expect(batchProblems(health({ this_worker: worker({ running: false }) }))[0].text).toBe(text);
    // A worker that stopped holding requests sends no heartbeat: it runs nothing.
    expect(
      batchProblems(
        health({
          this_worker: null,
          workers: [
            {
              worker_id: 'gone',
              running: 0,
              stalled: 2,
              lease_expires_at: NOW - 60,
              seen_at: null,
            },
          ],
          models: [model({ stalled: 2 })],
        }),
      ).map((problem) => problem.text)[0],
    ).toBe(text);
  });

  it('says when only the answering process’s worker is out', () => {
    const [problem] = batchProblems(
      health({
        this_worker: worker({ running: false }),
        workers: [
          {
            worker_id: 'host:1:abc',
            running: 0,
            stalled: 0,
            lease_expires_at: null,
            seen_at: null,
          },
          {
            worker_id: 'host:2:def',
            running: 3,
            stalled: 0,
            lease_expires_at: NOW + 60,
            seen_at: NOW,
          },
        ],
      }),
    );
    expect(problem.text).toBe(
      'The batch worker of the gateway process that answered is not running; another process still runs batch work. Check the gateway log.',
    );
  });

  it('says when the worker cannot read interactive load', () => {
    expect(
      batchProblems(health({ this_worker: worker({ shared_load_unavailable: true }) })),
    ).toEqual([
      {
        kind: 'shared_load',
        tone: 'error',
        text: 'The batch worker cannot read interactive load from the database, so it starts nothing until it can. Check the database.',
      },
    ]);
  });

  it('counts the requests a stopped process left running across models', () => {
    expect(
      batchProblems(
        health({ models: [model({ model_id: 'a', stalled: 2 }), model({ stalled: 1 })] }),
      ),
    ).toEqual([
      {
        kind: 'stalled',
        tone: 'warning',
        text: '3 requests were left running by a gateway process that stopped. They restart automatically; the cost of any already sent is unknown.',
      },
    ]);
    expect(batchProblems(health({ models: [model({ stalled: 1 })] }))[0].text).toBe(
      '1 request was left running by a gateway process that stopped. It restarts automatically; if it was already sent, its cost is unknown.',
    );
  });

  it('notes a release handoff and several processes, which need nothing done', () => {
    const problems = batchProblems(
      health({
        this_worker: worker({ draining: true }),
        workers: [
          {
            worker_id: 'host:1:abc',
            running: 2,
            stalled: 0,
            lease_expires_at: NOW + 60,
            seen_at: NOW,
          },
          {
            worker_id: 'host:2:def',
            running: 0,
            stalled: 0,
            lease_expires_at: null,
            seen_at: NOW - 3,
          },
        ],
      }),
    );
    expect(problems).toEqual([
      {
        kind: 'draining',
        tone: 'note',
        text: 'The batch worker is handing over to a new release; the new gateway process takes the work.',
      },
      {
        kind: 'several_workers',
        tone: 'note',
        text: '2 gateway processes run batch work; GPU waits, error pauses and owners held at their limit or budget are those of the process that answered.',
      },
    ]);
  });

  it('puts the most serious first', () => {
    const kinds = batchProblems(
      health({
        enabled: false,
        this_worker: worker({ running: false, shared_load_unavailable: true, draining: true }),
        workers: [],
        models: [model({ stalled: 1 })],
      }),
    ).map((problem) => problem.kind);
    expect(kinds).toEqual(['disabled', 'no_worker', 'shared_load', 'stalled', 'draining']);
  });
});

describe('liveWorkerCount', () => {
  it('counts the workers seen lately, not those that only hold requests', () => {
    expect(
      liveWorkerCount(
        health({
          workers: [
            { worker_id: 'a', running: 0, stalled: 0, lease_expires_at: null, seen_at: NOW },
            { worker_id: 'b', running: 0, stalled: 3, lease_expires_at: NOW - 9, seen_at: null },
          ],
        }),
      ),
    ).toBe(1);
  });
});
