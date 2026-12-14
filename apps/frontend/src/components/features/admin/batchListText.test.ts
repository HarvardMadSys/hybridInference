import { describe, expect, it } from 'vitest';

import {
  FINISHED_FILTERS,
  batchProgress,
  finishText,
  openBatchesSentence,
  ownerBatchesText,
  ownerLabel,
  ownerRequestsText,
  progressParts,
  progressText,
  roughDurationText,
  sortOpenBatches,
} from './batchListText';
import type { BatchLiveGroup, BatchLiveState } from './batchLiveState';
import type { AdminBatchUserSummary, BatchActivity, ConsoleBatch } from '@/lib/api/batches';

const NOW = 1_800_000_000;
const HOUR = 3600;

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

function state(group: BatchLiveGroup, label: string = group): BatchLiveState {
  return { kind: 'waiting', label, tone: 'waiting', finished: false, group };
}

function user(overrides: Partial<AdminBatchUserSummary> = {}): AdminBatchUserSummary {
  return {
    user_id: 'u-1',
    batches: 14,
    active: 0,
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
    last_created_at: NOW - HOUR,
    ...overrides,
  };
}

describe('openBatchesSentence', () => {
  it('counts batches by state, leaving out the states none is in', () => {
    const states = [
      ...Array.from({ length: 5 }, () => state('running')),
      ...Array.from({ length: 6 }, () => state('waiting')),
      state('paused'),
    ];
    expect(openBatchesSentence(states)).toBe('12 open batches: 5 running, 6 waiting, 1 paused.');
    expect(openBatchesSentence([state('waiting')])).toBe('1 open batch: 1 waiting.');
  });

  it('names the rest by their own label', () => {
    expect(
      openBatchesSentence([
        state('running'),
        state('other', 'Cancelling'),
        state('other', 'Cancelling'),
        state('other', 'In progress'),
      ]),
    ).toBe('4 open batches: 1 running, 2 cancelling, 1 in progress.');
  });

  it('says when there is none', () => {
    expect(openBatchesSentence([])).toBe('No open batches.');
  });
});

describe('sortOpenBatches', () => {
  it('puts running batches first, then waiting, then paused, then the rest, newest first in each', () => {
    const row = (id: string, group: BatchLiveGroup, created: number) => ({
      batch: batch({ id, created_at: created }),
      state: state(group),
    });
    const sorted = sortOpenBatches([
      row('other', 'other', 9),
      row('paused', 'paused', 8),
      row('old-waiting', 'waiting', 1),
      row('new-waiting', 'waiting', 5),
      row('running', 'running', 2),
    ]);
    expect(sorted.map(({ batch }) => batch.id)).toEqual([
      'running',
      'new-waiting',
      'old-waiting',
      'paused',
      'other',
    ]);
  });
});

describe('FINISHED_FILTERS', () => {
  it('offers every finished category and all of them, never the open one', () => {
    expect(FINISHED_FILTERS.map((filter) => filter.label)).toEqual([
      'All',
      'Completed',
      'With failures',
      'Cancelled',
    ]);
    expect(FINISHED_FILTERS.map((filter) => filter.value)).toEqual([
      '',
      'completed',
      'issues',
      'cancelled',
    ]);
  });
});

describe('batchProgress', () => {
  it('tells running from waiting requests in an open batch', () => {
    const progress = batchProgress(
      batch({
        request_counts: { total: 5000, completed: 1197, failed: 3 },
        activity: activity({ running: 8, stalled: 2, queued: 3790 }),
      }),
    );
    // Requests left by a stopped worker wait to restart: they are not running.
    expect(progress).toEqual({
      total: 5000,
      succeeded: 1197,
      failed: 3,
      notRun: 0,
      running: 8,
      waiting: 3792,
      split: true,
    });
    expect(progressText(progress, false)).toBe('1,200 of 5,000 requests done');
    expect(progressParts(progress).map((part) => part.text)).toEqual([
      '1,197 succeeded',
      '3 failed',
      '8 running',
      '3,792 waiting',
    ]);
  });

  it('counts expired and cancelled requests as not run, apart from failures', () => {
    const progress = batchProgress(
      batch({
        status: 'expired',
        category: 'issues',
        request_counts: { total: 10, completed: 4, failed: 4 },
        expired: 3,
        cancelled: 2,
        activity: null,
      }),
    );
    expect(progress).toMatchObject({ succeeded: 4, failed: 1, notRun: 5, running: 0, waiting: 0 });
    expect(progressText(progress, true)).toBe('4 of 10 requests succeeded');
  });

  it('says not finished, not waiting, where the gateway cannot tell running from waiting', () => {
    const progress = batchProgress(batch({ activity: undefined }));
    expect(progress.split).toBe(false);
    expect(progressParts(progress).map((part) => part.text)).toEqual(['10 not finished']);
  });

  it('says when a batch has no requests', () => {
    const progress = batchProgress(
      batch({ request_counts: { total: 0, completed: 0, failed: 0 } }),
    );
    expect(progressText(progress, false)).toBe('No requests yet');
    expect(progressText(progress, true)).toBe('No requests');
  });
});

describe('finishText', () => {
  const running = batch({
    request_counts: { total: 10_000, completed: 6_000, failed: 400 },
    started_at: NOW - HOUR,
    expires_at: NOW + 24 * HOUR,
  });

  it('extrapolates the time left from the pace so far, roughly, exact on hover', () => {
    // 6,400 done in an hour, 3,600 left: 34 minutes more, said to five minutes.
    const finish = finishText(running, NOW);
    expect(finish).toMatchObject({ text: 'about 35 min left', late: false });
    expect(finish?.title).toContain('6,400 of 10,000 requests in 1 h');
    expect(finish?.title).toContain('it finishes in about 34 min, around');
  });

  it('measures the pace from the start it is given, not from when the batch became runnable', () => {
    // Runnable 2 h before its first request started 30 min ago: 6,400 done
    // in 30 min, so 3,600 more take about 17 min, not the 1 h 25 min that
    // the whole 2.5 h would give.
    const waited = { ...running, started_at: NOW - 150 * 60 };
    expect(finishText(waited, NOW)?.text).toBe('about 1.5 h left');
    const finish = finishText(waited, NOW, NOW - 30 * 60);
    expect(finish?.text).toBe('about 15 min left');
    expect(finish?.title).toContain('6,400 of 10,000 requests in 30 min');
  });

  it('warns when the window closes first', () => {
    const finish = finishText({ ...running, expires_at: NOW + 600 }, NOW);
    expect(finish).toMatchObject({ text: 'Won’t finish before its window closes', late: true });
    expect(finish?.title).toContain('requests not started by then expire');
  });

  it('gives none without a pace', () => {
    expect(finishText({ ...running, started_at: null }, NOW)).toBeNull();
    expect(finishText(running, NOW, null)).toBeNull();
  });
});

describe('roughDurationText', () => {
  it('says how long is left to five minutes, half hours, hours, then days', () => {
    expect(roughDurationText(40)).toBe('5 min');
    expect(roughDurationText(34 * 60)).toBe('35 min');
    expect(roughDurationText(57 * 60)).toBe('55 min');
    expect(roughDurationText(58 * 60)).toBe('1 h');
    expect(roughDurationText(3 * 3600 + 48 * 60)).toBe('4 h');
    expect(roughDurationText(5 * 3600 + 40 * 60)).toBe('5.5 h');
    expect(roughDurationText(9 * 3600 + 40 * 60)).toBe('9.5 h');
    expect(roughDurationText(14 * 3600 + 20 * 60)).toBe('14 h');
    expect(roughDurationText(3 * 24 * 3600)).toBe('3 d');
  });
});

describe('owner usage', () => {
  it('names an owner by display name, then email, then id', () => {
    expect(ownerLabel('u-1', 'Ada', 'ada@x.test')).toBe('Ada');
    expect(ownerLabel('u-1', null, 'ada@x.test')).toBe('ada@x.test');
    expect(ownerLabel('u-1')).toBe('u-1');
  });

  it('counts batches, the open ones in parentheses', () => {
    expect(ownerBatchesText(user())).toBe('14');
    expect(ownerBatchesText(user({ active: 2 }))).toBe('14 (2 open)');
  });

  it('counts requests and those that failed or expired, with every part and the tokens on hover', () => {
    const requests = ownerRequestsText(user());
    // 150 failed and 50 expired; no success share while 100 are not finished.
    expect(requests.text).toBe('12,400');
    expect(requests.failed).toBe('200 failed or expired');
    expect(requests.title).toBe(
      '12,000 succeeded, 150 failed, 50 expired unrun, 100 cancelled, 100 not finished. Tokens: 12.9M in, 4,200 out, 250 cached.',
    );
  });

  it('says failed alone when none expired, and nothing when none failed', () => {
    expect(ownerRequestsText(user({ failed: 30, expired: 0 })).failed).toBe('30 failed');
    const requests = ownerRequestsText(
      user({ requests: 10, completed: 0, failed: 0, cancelled: 0, expired: 0 }),
    );
    expect(requests.text).toBe('10');
    expect(requests.failed).toBeNull();
  });

  it('says which batches ran before cached input was recorded', () => {
    expect(ownerRequestsText(user({ cache_unrecorded_batches: 1 })).title).toContain(
      '250 cached (1 batch ran before cached input was recorded)',
    );
  });
});
