import { describe, expect, it } from 'vitest';
import { parseStreamEvent } from './api';
import { decodeRate, finishNote, lastRequestHistory, requestHistory, type Message } from './turns';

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

describe('lastRequestHistory', () => {
  const user = (id: string, content: string): Message => ({ id, role: 'user', content });
  const reply = (id: string, content: string, extra: Partial<Message> = {}): Message => ({
    id,
    role: 'assistant',
    content,
    ...extra,
  });

  it.each<[string, Message]>([
    ['finished', reply('a2', 'second answer')],
    ['failed', reply('a2', 'partial', { status: 'error', error: 'boom' })],
    ['stopped', reply('a2', 'partial', { status: 'aborted' })],
    ['still empty', reply('a2', '')],
  ])('ends with the question when the last reply is %s', (_state, last) => {
    expect(
      lastRequestHistory([user('u1', 'one'), reply('a1', 'first'), user('u2', 'two'), last]),
    ).toEqual([
      { role: 'user', content: 'one' },
      { role: 'assistant', content: 'first' },
      { role: 'user', content: 'two' },
    ]);
  });

  it('keeps the tool results a continuation was sent with', () => {
    const toolCalls = [
      { id: 'c1', name: 'lookup', arguments: '{}', status: 'done' as const, result: '42' },
    ];
    expect(
      lastRequestHistory([
        user('u1', 'one'),
        reply('a1', '', { toolCalls }),
        reply('a2', 'It is 42.'),
      ]),
    ).toEqual([
      { role: 'user', content: 'one' },
      { role: 'assistant', content: '', toolCalls },
    ]);
  });

  it('is empty before anything is sent', () => {
    expect(lastRequestHistory([])).toEqual([]);
  });
});

describe('decodeRate', () => {
  it('measures tokens over the time after the first token', () => {
    // 100 tokens, 3s total of which 1s was TTFT: 50 tok/s, not 33.3.
    expect(decodeRate(reply('x', { completionTokens: 100, durationMs: 3000, ttftMs: 1000 }))).toBe(
      50,
    );
  });

  it('leaves out reasoning tokens that were never streamed', () => {
    // 2100 tokens, 2000 of them spent before the first answer token arrived.
    const hidden = { completionTokens: 2100, reasoningTokens: 2000, durationMs: 11000 };
    expect(decodeRate(reply('x', { ...hidden, ttftMs: 10000 }))).toBe(100);
    // Streamed reasoning started the clock, so its tokens count.
    expect(decodeRate(reply('x', { ...hidden, ttftMs: 1000, reasoningContent: 'hmm' }))).toBe(210);
    expect(decodeRate(reply('x', { ...hidden, ttftMs: 10000, reasoningTokens: 2100 }))).toBeNull();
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

  it('explains a reply cut short on the Responses and Anthropic Messages APIs', () => {
    const note = (event: ReturnType<typeof parseStreamEvent>) =>
      finishNote(reply('partial', { finishReason: event?.finishReason }));
    const responses = (reason: string) =>
      parseStreamEvent('responses', {
        type: 'response.incomplete',
        response: { status: 'incomplete', incomplete_details: { reason } },
      });
    const messages = (reason: string) =>
      parseStreamEvent('messages', { type: 'message_delta', delta: { stop_reason: reason } });

    expect(note(responses('max_output_tokens'))).toMatch(/Cut off at the Max Tokens limit/);
    expect(note(messages('max_tokens'))).toMatch(/Cut off at the Max Tokens limit/);
    expect(note(responses('content_filter'))).toMatch(/content filter/);
    expect(note(messages('refusal'))).toMatch(/content filter/);
    expect(note(messages('end_turn'))).toBeNull();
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
