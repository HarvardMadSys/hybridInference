import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { APIError } from '@/lib/utils/errors';

import { comparisonTable, isConcurrencyLimit, sendWhenSlotFrees, type Slots } from './compare';
import type { Message } from './turns';

// As `_playground_slot` words it; test_playground_published_admission.py pins the sentence.
const REFUSED = new APIError('UNKNOWN_ERROR', 'Too many concurrent requests (limit: 1).', 429);

describe('isConcurrencyLimit', () => {
  it('tells the concurrency cap from a spent quota', () => {
    expect(isConcurrencyLimit(REFUSED)).toBe(true);
    expect(
      isConcurrencyLimit(new APIError('UNKNOWN_ERROR', 'Daily quota exhausted; it resets.', 429)),
    ).toBe(false);
    expect(isConcurrencyLimit(new Error('Too many concurrent requests'))).toBe(false);
  });
});

describe('sendWhenSlotFrees', () => {
  beforeEach(() => vi.useFakeTimers());
  afterEach(() => vi.useRealTimers());

  it('waits for a running turn to end, then sends again', async () => {
    const slots: Slots = { held: new Set(['a', 'b']), freed: 0 };
    const send = vi.fn().mockRejectedValueOnce(REFUSED).mockResolvedValue('ok');
    const onWait = vi.fn();
    const sent = sendWhenSlotFrees(slots, 'c', new AbortController().signal, send, onWait);

    await vi.advanceTimersByTimeAsync(5000);
    expect(onWait).toHaveBeenCalledOnce();
    expect(send).toHaveBeenCalledOnce();
    expect(slots.held.has('c')).toBe(false);

    // One of the two ends; the other still runs.
    slots.held.delete('a');
    slots.freed += 1;
    await vi.advanceTimersByTimeAsync(1000);
    await expect(sent).resolves.toBe('ok');
    expect(slots.held.has('c')).toBe(true);
  });

  it('counts a slot that freed up while the refusal was on its way', async () => {
    const slots: Slots = { held: new Set(['a', 'b']), freed: 0 };
    const send = vi
      .fn()
      .mockImplementationOnce(async () => {
        slots.held.delete('a');
        slots.freed += 1;
        throw REFUSED;
      })
      .mockResolvedValue('ok');
    const sent = sendWhenSlotFrees(slots, 'c', new AbortController().signal, send, vi.fn());
    await vi.advanceTimersByTimeAsync(1000);
    await expect(sent).resolves.toBe('ok');
  });

  it('asks again now and then, for a slot that frees up outside the page', async () => {
    const slots: Slots = { held: new Set(['a']), freed: 0 };
    const send = vi.fn().mockRejectedValueOnce(REFUSED).mockResolvedValue('ok');
    const sent = sendWhenSlotFrees(slots, 'c', new AbortController().signal, send, vi.fn());
    await vi.advanceTimersByTimeAsync(9000);
    expect(send).toHaveBeenCalledOnce();
    await vi.advanceTimersByTimeAsync(1000);
    await expect(sent).resolves.toBe('ok');
  });

  it('gives up with the refusal when nothing on the page holds a slot', async () => {
    const slots: Slots = { held: new Set(), freed: 0 };
    const send = vi.fn().mockRejectedValue(REFUSED);
    const sent = sendWhenSlotFrees(slots, 'c', new AbortController().signal, send, vi.fn());
    const outcome = expect(sent).rejects.toBe(REFUSED);
    await vi.advanceTimersByTimeAsync(60_000);
    await outcome;
    expect(send).toHaveBeenCalledTimes(10);
  });

  it('passes any other failure on, and stops waiting when aborted', async () => {
    const slots: Slots = { held: new Set(['a']), freed: 0 };
    const down = new APIError('SERVER_ERROR', 'down', 502);
    const failing = vi.fn().mockRejectedValue(down);
    const signal = new AbortController().signal;
    await expect(sendWhenSlotFrees(slots, 'c', signal, failing, vi.fn())).rejects.toBe(down);
    // The caller counts the slot as freed only if it is still held here.
    expect(slots.held.has('c')).toBe(true);
    slots.held.delete('c');

    const ctrl = new AbortController();
    const send = vi.fn().mockRejectedValue(REFUSED);
    const waiting = sendWhenSlotFrees(slots, 'c', ctrl.signal, send, vi.fn());
    const outcome = expect(waiting).rejects.toMatchObject({ name: 'AbortError' });
    await vi.advanceTimersByTimeAsync(1500);
    ctrl.abort();
    await outcome;
    expect(send).toHaveBeenCalledOnce();
  });
});

describe('comparisonTable', () => {
  const user: Message = { id: 'u', role: 'user', content: 'a | b?\nAnd c?' };
  const format = (cost: Message['cost']) => (cost ? `$${cost.cost_usd}` : '—');

  it('gives a row per answer, with nothing in a cell that breaks the table', () => {
    const table = comparisonTable(
      [
        {
          id: '1',
          selectedModelId: 'glm',
          messages: [
            user,
            {
              id: 'r1',
              role: 'assistant',
              content: 'x || y\n\nz',
              modelName: 'GLM',
              ttftMs: 100,
              durationMs: 2100,
              promptTokens: 12,
              completionTokens: 80,
              cost: { cost_usd: 0.01 },
            },
          ],
        },
        {
          id: '2',
          selectedModelId: 'ds',
          messages: [
            user,
            {
              id: 'r2',
              role: 'assistant',
              content: '',
              modelId: 'ds',
              status: 'error',
              error: 'no',
            },
          ],
        },
      ],
      format,
    );
    expect(table.split('\n')).toEqual([
      '| Prompt | Model | Answer | First token | Tokens/s | Input tokens | Output tokens | Cost |',
      '| --- | --- | --- | --- | --- | --- | --- | --- |',
      '| a \\| b?<br>And c? | GLM | x \\|\\| y<br><br>z | 100 ms | 40.0 | 12 | 80 | $0.01 |',
      '| a \\| b?<br>And c? | ds | Error: no | — | — | — | — | — |',
    ]);
  });

  it('keeps a round together when a column was added after the first one', () => {
    const turn = (n: number, model: string): Message[] => [
      { id: `${model}-u${n}`, role: 'user', content: `q${n}` },
      { id: `${model}-r${n}`, role: 'assistant', content: `${model}${n}`, modelName: model },
    ];
    const table = comparisonTable(
      [
        { id: '1', selectedModelId: 'a', messages: [...turn(1, 'a'), ...turn(2, 'a')] },
        { id: '2', selectedModelId: 'c', messages: turn(2, 'c') },
      ],
      format,
    );
    const rows = table.split('\n').slice(2);
    expect(rows.map((row) => row.split(' | ')[2])).toEqual(['a1', 'a2', 'c2']);
  });
});
