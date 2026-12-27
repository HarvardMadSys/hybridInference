// Streaming client for the docs RAG assistant (`POST /v1/rag/chat`).
//
// The backend streams Server-Sent Events: first a `{type:"sources"}` event with
// the retrieved citations, then OpenAI-format completion chunks, then `[DONE]`.

import { config } from '@/config/env';
import { fetchWithAuth, jsonOrThrow, safeFetch } from '@/lib/api/client';
import { APIError } from '@/lib/utils/errors';

interface ChatMessage {
  role: 'user' | 'assistant';
  content: string;
}

// Only the question and the six turns before it reach the model
// (MAX_HISTORY_MESSAGES in apps/backend/serving/rag/pipeline.py), and the
// server refuses a turn longer than 32,000 characters or a request of more than
// 50 turns (apps/backend/serving/servers/routers/rag.py), so a long
// conversation sends only those six, each cut to that length. The page keeps
// the question to that length as it is typed.
const HISTORY_TURNS = 6;
export const MAX_TURN_CHARS = 32_000;

// The first `max` UTF-16 units of `text`, less the first half of a surrogate
// pair the cut would split: alone it is no character, and the server would
// take it into the conversation as one it cannot encode.
function cutTurn(text: string, max: number): string {
  if (text.length <= max) return text;
  const last = text.charCodeAt(max - 1);
  return text.slice(0, last >= 0xd800 && last <= 0xdbff ? max - 1 : max);
}

function turnsToSend(messages: ChatMessage[]): ChatMessage[] {
  if (messages.length === 0) return messages;
  const question = messages[messages.length - 1];
  const history = messages
    .slice(Math.max(0, messages.length - 1 - HISTORY_TURNS), -1)
    .map((m) => ({ role: m.role, content: cutTurn(m.content, MAX_TURN_CHARS) }));
  return [...history, question];
}

export interface RagSource {
  n: number;
  id: string;
  source: string;
  title: string;
  score: number;
}

interface StreamRagChatOptions {
  messages: ChatMessage[];
  /** Asked without an account, where the deployment lets visitors ask. */
  visitor?: boolean;
  signal?: AbortSignal;
  onSources?: (sources: RagSource[]) => void;
  onToken?: (delta: string) => void;
}

function handleEvent(raw: string, opts: StreamRagChatOptions): boolean {
  // Returns true when the stream signalled completion ([DONE]).
  // Collect every `data:` line in the event (SSE allows multiple, joined by \n)
  // and tolerate CRLF line endings that a proxy/CDN may introduce.
  const dataLines = raw
    .split(/\r?\n/)
    .filter((l) => l.startsWith('data:'))
    .map((l) => l.replace(/^data:\s?/, ''));
  if (!dataLines.length) return false;

  const payload = dataLines.join('\n').trim();
  if (payload === '') return false;
  if (payload === '[DONE]') return true;

  let obj: unknown;
  try {
    obj = JSON.parse(payload);
  } catch {
    return false; // keep-alive / comment / non-JSON noise
  }

  const data = obj as Record<string, unknown>;
  // The upstream chat endpoint reports a mid-stream failure as an in-band
  // `data: {"error": ...}` event (HTTP 200 already sent) — surface it as an error.
  if (data.error) {
    const err = data.error as { message?: string };
    const message = typeof data.error === 'string' ? data.error : err?.message;
    throw new APIError('UPSTREAM_ERROR', message || 'The model returned an error.');
  }
  if (data.type === 'sources' && Array.isArray(data.sources)) {
    opts.onSources?.(data.sources as RagSource[]);
    return false;
  }
  const choices = data.choices as Array<{ delta?: { content?: unknown } }> | undefined;
  const delta = choices?.[0]?.delta?.content;
  if (typeof delta === 'string' && delta.length > 0) {
    opts.onToken?.(delta);
  }
  return false;
}

export async function streamRagChat(opts: StreamRagChatOptions): Promise<void> {
  const init: RequestInit = {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      messages: turnsToSend(opts.messages),
      stream: true,
    }),
    signal: opts.signal,
  };
  // A visitor has no session to refresh first, or to end on a refusal.
  const resp = opts.visitor
    ? await safeFetch(`${config.apiBase}/v1/rag/chat`, { ...init, credentials: 'omit' })
    : await fetchWithAuth(config.apiBase, '/v1/rag/chat', init);

  if (!resp.ok || !resp.body) {
    // Reuse the shared error mapper for a typed APIError with a useful message.
    await jsonOrThrow(resp);
    return;
  }

  const reader = resp.body.getReader();
  const decoder = new TextDecoder();
  let buffer = '';

  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });

    // Event boundary is a blank line — match both LF (\n\n) and CRLF (\r\n\r\n).
    // The regex naturally waits for a complete boundary even if it spans reads.
    const boundary = /\r?\n\r?\n/;
    let m: RegExpExecArray | null;
    while ((m = boundary.exec(buffer))) {
      const event = buffer.slice(0, m.index);
      buffer = buffer.slice(m.index + m[0].length);
      if (handleEvent(event, opts)) return;
    }
  }

  // Flush any trailing event without a terminating blank line.
  if (buffer.trim()) handleEvent(buffer, opts);
}
