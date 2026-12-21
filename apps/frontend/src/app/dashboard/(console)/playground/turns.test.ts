import { describe, expect, it } from 'vitest';
import { decodeRate, finishNote, requestHistory, type Message } from './turns';

let n = 0;
const user = (content: string): Message => ({ id: `u${n++}`, role: 'user', content });
const reply = (content: string, extra: Partial<Message> = {}): Message => ({
  id: `a${n++}`,
  role: 'assistant',
  content,
  ...extra,
});

describe('requestHistory', () => {
  it('never sends display-only fields', () => {
    const [, assistant] = requestHistory([
      user('q'),
      reply('a', { reasoningContent: 'thoughts', modelName: 'GLM', durationMs: 5 }),
    ]);
    expect(Object.keys(assistant)).toEqual(['role', 'content']);
  });
});

describe('decodeRate', () => {
  it('measures tokens over the time after the first token', () => {
    // 100 tokens, 3s total of which 1s was TTFT: 50 tok/s, not 33.3.
    expect(decodeRate(reply('x', { completionTokens: 100, durationMs: 3000, ttftMs: 1000 }))).toBe(
      50,
    );
  });

  it('has no rate without a token count or decode time', () => {
    expect(decodeRate(reply('x', { durationMs: 3000, ttftMs: 1000 }))).toBeNull();
    expect(
      decodeRate(reply('x', { completionTokens: 1, durationMs: 500, ttftMs: 500 })),
    ).toBeNull();
  });
});

describe('finishNote', () => {
  it('says the budget went on reasoning when no answer came', () => {
    expect(
      finishNote(reply('', { finishReason: 'length', reasoningContent: 'long thoughts' })),
    ).toMatch(/reasoning and never answered/);
  });
});

describe('assistant continuations', () => {
  const call = {
    id: 'call-1',
    name: 'search',
    arguments: '{}',
    status: 'done' as const,
    result: 'found it',
  };

  it('keeps every usable assistant reply after one user message', () => {
    expect(
      requestHistory([
        user('q'),
        reply('', { toolCalls: [call] }),
        reply('Here is the answer.', { toolCalls: [call] }),
      ]),
    ).toEqual([
      { role: 'user', content: 'q' },
      { role: 'assistant', content: '', toolCalls: [call] },
      { role: 'assistant', content: 'Here is the answer.', toolCalls: [call] },
    ]);
  });

  it('skips a failed continuation but keeps the replies before it', () => {
    expect(
      requestHistory([
        user('q'),
        reply('', { toolCalls: [call] }),
        reply('', { status: 'error', error: 'HTTP 502' }),
        user('next'),
      ]),
    ).toEqual([
      { role: 'user', content: 'q' },
      { role: 'assistant', content: '', toolCalls: [call] },
      { role: 'user', content: 'next' },
    ]);
  });
});

describe('unrun tool calls', () => {
  it('drops a tool-only reply that has no replayable call', () => {
    expect(
      requestHistory([
        user('q1'),
        reply('', {
          toolCalls: [
            { id: 'c1', name: 'search', arguments: '{}', complete: true, status: undefined },
          ],
        }),
        user('q2'),
      ]),
    ).toEqual([{ role: 'user', content: 'q2' }]);
  });
});
