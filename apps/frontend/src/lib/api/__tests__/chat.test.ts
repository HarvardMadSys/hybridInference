import { beforeEach, describe, expect, it, vi } from 'vitest';

const fetchWithAuth = vi.fn();

vi.mock('@/lib/api/client', () => ({
  fetchWithAuth: (...args: unknown[]) => fetchWithAuth(...args),
  jsonOrThrow: vi.fn(),
}));

import { streamRagChat } from '../chat';

type Turn = { role: 'user' | 'assistant'; content: string };

function done(): Response {
  return new Response('data: [DONE]\n\n', { headers: { 'Content-Type': 'text/event-stream' } });
}

function sentTurns(): Turn[] {
  const [, path, init] = fetchWithAuth.mock.calls[0] as [string, string, RequestInit];
  expect(path).toBe('/v1/rag/chat');
  return JSON.parse(String(init.body)).messages;
}

beforeEach(() => {
  fetchWithAuth.mockReset();
  fetchWithAuth.mockImplementation(async () => done());
});

describe('streamRagChat', () => {
  it('sends the question with only the six turns before it that the server reads', async () => {
    const conversation: Turn[] = Array.from({ length: 60 }, (_, i) => ({
      role: i % 2 === 0 ? 'user' : 'assistant',
      content: `turn ${i}`,
    }));
    conversation.push({ role: 'user', content: 'latest question' });

    await streamRagChat({ messages: conversation });

    expect(sentTurns()).toEqual([
      ...conversation.slice(54, 60),
      { role: 'user', content: 'latest question' },
    ]);
  });

  it('sends a short conversation whole', async () => {
    const conversation: Turn[] = [
      { role: 'user', content: 'first' },
      { role: 'assistant', content: 'answer' },
      { role: 'user', content: 'second' },
    ];

    await streamRagChat({ messages: conversation });

    expect(sentTurns()).toEqual(conversation);
  });

  it('cuts an earlier turn to the length the server accepts, never the question', async () => {
    const question = 'q'.repeat(40_000);

    await streamRagChat({
      messages: [
        { role: 'user', content: 'first' },
        { role: 'assistant', content: 'a'.repeat(40_000) },
        { role: 'user', content: question },
      ],
    });

    const sent = sentTurns();
    expect(sent[1].content).toBe('a'.repeat(32_000));
    expect(sent[2].content).toBe(question);
  });

  // Cut between the halves of a surrogate pair, a turn sent the first half
  // alone, which is no character at all.
  it('never cuts an earlier turn inside a character', async () => {
    await streamRagChat({
      messages: [
        { role: 'assistant', content: 'a'.repeat(31_999) + '\u{1F600}'.repeat(4) },
        { role: 'assistant', content: 'b'.repeat(31_998) + '\u{1F600}'.repeat(4) },
        { role: 'user', content: 'question' },
      ],
    });

    const sent = sentTurns();
    expect(sent[0].content).toBe('a'.repeat(31_999));
    expect(sent[1].content).toBe(`${'b'.repeat(31_998)}\u{1F600}`);
    expect(sent[1].content).toHaveLength(32_000);
  });
});
