import { beforeEach, describe, expect, it, vi } from 'vitest';

const fetchWithAuth = vi.fn();
const safeFetch = vi.fn();

vi.mock('@/lib/api/client', () => ({
  fetchWithAuth: (...args: unknown[]) => fetchWithAuth(...args),
  safeFetch: (...args: unknown[]) => safeFetch(...args),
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
  it("sends a visitor's question without the session", async () => {
    safeFetch.mockImplementation(async () => done());

    await streamRagChat({ messages: [{ role: 'user', content: 'question' }], visitor: true });

    expect(fetchWithAuth).not.toHaveBeenCalled();
    const [url, init] = safeFetch.mock.calls[0] as [string, RequestInit];
    expect(url).toMatch(/\/v1\/rag\/chat$/);
    expect(init.credentials).toBe('omit');
    expect(new Headers(init.headers).has('Authorization')).toBe(false);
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
