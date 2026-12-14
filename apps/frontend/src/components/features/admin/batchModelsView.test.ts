import { describe, expect, it } from 'vitest';

import { exactText } from './batchHealthText';
import type { ModelLiveState } from './batchLiveState';
import {
  failedNodeText,
  gpuJobRows,
  hostPolicyText,
  jobTitle,
  sortModelRows,
  waitingCell,
} from './batchModelsView';
import type {
  BatchHealthModel,
  ModelQueue,
  ModelQueueFailedNode,
  ModelQueueJob,
  ModelQueueModel,
} from '@/lib/api/batches';

const NOW = 1_800_000_000;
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
    ...overrides,
  };
}

function state(kind: ModelLiveState['kind'], tone: ModelLiveState['tone']): ModelLiveState {
  return { kind, label: kind, tone };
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
    batch_queued: 0,
    batch_running: 0,
    ...overrides,
  };
}

function queue(models: ModelQueueModel[]): ModelQueue {
  return {
    configured: true,
    error: null,
    cluster: 'FASRC',
    scheduler: 'slurm',
    generated_at: NOW,
    refreshed_at: NOW,
    started_at: null,
    poll_interval_seconds: 60,
    policy: null,
    models,
    failed_nodes: [],
  };
}

describe('sortModelRows', () => {
  it('lists stuck models first, then waiting, running and quiet ones, each by name', () => {
    const rows = sortModelRows([
      { model: model({ model_id: 'idle' }), state: state('idle', 'neutral') },
      { model: model({ model_id: 'run' }), state: state('running', 'running') },
      { model: model({ model_id: 'wait-b' }), state: state('gpu_wait', 'waiting') },
      { model: model({ model_id: 'wait-a' }), state: state('full', 'waiting') },
      { model: model({ model_id: 'stop' }), state: state('stopped', 'blocked') },
    ]);
    expect(rows.map((row) => row.model.model_id)).toEqual([
      'stop',
      'wait-a',
      'wait-b',
      'run',
      'idle',
    ]);
  });
});

describe('waitingCell', () => {
  it('counts every queued request and says how long the oldest has waited', () => {
    const cell = waitingCell(
      model({
        ready: 1000,
        backing_off: 92,
        paused: 60,
        held: 40,
        oldest_ready_at: NOW - 2 * HOUR,
      }),
      state('running', 'running'),
      NOW,
    );
    expect(cell.total).toBe(1192);
    expect(cell.notes.map((note) => note.text)).toEqual([
      'oldest 2 h',
      '60 paused for their owners',
      '40 not runnable now',
    ]);
    // Paused for any of the owner's reasons, not only a spent quota or budget.
    expect(cell.notes[1].title).toBe(
      'In batches paused for their owners (a spent quota or budget, their plan or a suspended organization)',
    );
  });

  it('names the next retry only while the model itself takes work', () => {
    const backingOff = model({ ready: 1, backing_off: 3, next_retry_at: NOW + 40 });
    expect(
      waitingCell(backingOff, state('full', 'waiting'), NOW).notes.map((n) => n.text),
    ).toContain('next try in 40 s');
    // The state already says when a retrying or GPU-waiting model tries next.
    for (const kind of ['retrying', 'gpu_wait'] as const) {
      expect(
        waitingCell(backingOff, state(kind, 'waiting'), NOW).notes.map((n) => n.text),
      ).not.toContain('next try in 40 s');
    }
  });

  it('leaves out a part the state already names', () => {
    const paused = waitingCell(model({ paused: 5 }), state('owner_paused', 'neutral'), NOW);
    expect(paused).toEqual({ total: 5, notes: [] });
    const held = waitingCell(model({ held: 2 }), state('held', 'neutral'), NOW);
    expect(held).toEqual({ total: 2, notes: [] });
  });
});

describe('gpuJobRows', () => {
  it('gives a row to models with a job or with batch requests, furthest from serving first', () => {
    const { rows, idle } = gpuJobRows(
      queue([
        hostModel({
          model: 'serving',
          state: 'serving',
          jobs: [job({ state: 'RUNNING', started_at: NOW - HOUR, ends_at: NOW + HOUR })],
        }),
        hostModel({ model: 'quiet-b' }),
        hostModel({ model: 'pending', state: 'queued', jobs: [job({ reason: 'Priority' })] }),
        hostModel({ model: 'orphan', batch_queued: 7 }),
        hostModel({ model: 'quiet-a', batch_queued: null }),
        hostModel({
          model: 'loading',
          state: 'loading',
          jobs: [job({ state: 'RUNNING', started_at: NOW - 60 })],
        }),
      ]),
      NOW,
    );
    expect(rows.map((row) => [row.model.model, row.job.kind])).toEqual([
      ['orphan', 'none'],
      ['pending', 'pending'],
      ['loading', 'starting'],
      ['serving', 'serving'],
    ]);
    expect(idle.map((entry) => entry.model)).toEqual(['quiet-a', 'quiet-b']);
  });

  it('puts the models with more batch requests waiting first within a kind', () => {
    const { rows } = gpuJobRows(
      queue([
        hostModel({ model: 'a', state: 'queued', jobs: [job()], batch_queued: 3 }),
        hostModel({ model: 'b', state: 'queued', jobs: [job()], batch_queued: 30 }),
      ]),
      NOW,
    );
    expect(rows.map((row) => row.model.model)).toEqual(['b', 'a']);
  });

  it('finds the job queued to take over from a serving one', () => {
    const next = job({ job_id: '2', reason: 'Priority' });
    const { rows } = gpuJobRows(
      queue([
        hostModel({
          state: 'serving',
          jobs: [job({ job_id: '1', state: 'RUNNING', ends_at: NOW + 600 }), next],
        }),
      ]),
      NOW,
    );
    expect(rows[0].successor).toBe(next);
    expect(rows[0].job.job?.job_id).toBe('1');
  });
});

describe('jobTitle', () => {
  it('gives the scheduler’s own words', () => {
    expect(jobTitle(job({ job_id: '1001', reason: 'Priority', partition: 'gpu_requeue' }))).toBe(
      'Job 1001 · PENDING (Priority) · partition gpu_requeue',
    );
    expect(
      jobTitle(job({ job_id: null, state: 'RUNNING', partition: null, nodes: 'node-3' })),
    ).toBe('Job · RUNNING · on node-3');
  });
});

describe('failedNodeText', () => {
  const models = [
    hostModel({ model: 'meta-llama/Llama-3.1-8B-Instruct', job_name: 'od-llama' }),
    hostModel({ model: 'Qwen/Qwen3-8B', job_name: 'od-qwen' }),
  ];
  function node(overrides: Partial<ModelQueueFailedNode> = {}): ModelQueueFailedNode {
    return {
      node: 'node-7',
      jobs: ['od-llama'],
      last_failed_at: NOW - 600,
      avoided_until: NOW + 5 * HOUR,
      avoided_by_all: false,
      ...overrides,
    };
  }

  it('says for how long the node is avoided, with the failed jobs on hover', () => {
    const line = failedNodeText(node(), models, NOW);
    expect(line.text).toBe('Avoiding node-7 for 5 h more: a job failed there.');
    expect(line.title).toBe(`Avoided until ${exactText(NOW + 5 * HOUR)}\nFailed jobs: od-llama`);
    // Only some models keep off it: a note, not a warning.
    expect(line.warn).toBe(false);
  });

  it('counts several failed jobs, and names the models that keep off the node on hover', () => {
    const line = failedNodeText(
      node({ jobs: ['fi-apertus-51233990', 'fi-apertus-51234001'] }),
      [
        hostModel({ model: 'swiss-ai/Apertus-70B-Instruct', avoided_nodes: ['node-7'] }),
        hostModel({ model: 'Qwen/Qwen3-8B', avoided_nodes: ['node-9'] }),
      ],
      NOW,
    );
    expect(line.text).toBe('Avoiding node-7 for 5 h more: 2 jobs failed there.');
    expect(line.title).toContain(
      'Kept off by the next jobs of: swiss-ai/Apertus-70B-Instruct\nFailed jobs: fi-apertus-51233990, fi-apertus-51234001',
    );
    expect(line.title).not.toContain('Qwen/Qwen3-8B');
  });

  it('warns when every model avoids a node, naming the models whose jobs failed there', () => {
    const line = failedNodeText(
      node({ jobs: ['od-llama', 'od-qwen'], avoided_by_all: true }),
      models,
      NOW,
    );
    expect(line.text).toBe(
      'Every model avoids node-7 for 5 h more: jobs of meta-llama/Llama-3.1-8B-Instruct, Qwen/Qwen3-8B failed there.',
    );
    expect(line.warn).toBe(true);
  });

  it('keeps a job name it cannot map, and leaves out a time that has passed', () => {
    const line = failedNodeText(
      node({ jobs: ['od-gone', 'od-llama'], avoided_until: NOW - 10, avoided_by_all: true }),
      models,
      NOW,
    );
    expect(line.text).toBe(
      'Every model avoids node-7: jobs of od-gone, meta-llama/Llama-3.1-8B-Instruct failed there.',
    );
    expect(failedNodeText(node({ jobs: [], avoided_until: null }), models, NOW)).toEqual({
      text: 'Avoiding node-7: a job failed there.',
      title: undefined,
      warn: false,
    });
  });
});

describe('hostPolicyText', () => {
  it('says how the host manages its jobs', () => {
    expect(
      hostPolicyText({
        pending_idle_cancel_seconds: 86_400,
        running_idle_stop_seconds: 300,
        renew_before_seconds: 1200,
        node_avoid_seconds: 6 * HOUR,
      }),
    ).toBe(
      'On this host, a job waiting for a node is cancelled after 1 d without a request; a serving job is stopped after 5 min without one; a model still in demand gets its next job 20 min before the walltime ends, to take over at the walltime; a node where a job failed is avoided for 6 h, by every model once jobs of two have failed there.',
    );
  });

  it('says nothing without a policy', () => {
    expect(hostPolicyText(null)).toBeNull();
    expect(
      hostPolicyText({
        pending_idle_cancel_seconds: null,
        running_idle_stop_seconds: null,
        renew_before_seconds: null,
        node_avoid_seconds: null,
      }),
    ).toBeNull();
  });
});
