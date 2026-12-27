/** Pure helpers for the Playground's comparisons, kept apart so they can be unit-tested. */

import { APIError } from '@/lib/utils/errors';

import { decodeRate, type Message } from './turns';

/** A comparison is two to four sessions shown side by side. */
export const MIN_COLUMNS = 2;
export const MAX_COLUMNS = 4;

/** What a comparison reads of the session behind a column. */
export interface CompareColumn {
  id: string;
  selectedModelId: string;
  messages: Message[];
}

/** The page's turns the gateway may be running, and how many have ended so far. */
export interface Slots {
  held: Set<string>;
  freed: number;
}

/** The pause the gateway asks for (`Retry-After: 1`) when an account is at its cap. */
const SLOT_RETRY_MS = 1000;
/** How often a waiting turn asks anyway: a slot can also free up outside the page. */
const SLOT_RECHECK_MS = 10_000;
/** Tries while no turn of this page holds a slot, so another tab or key must. */
const SLOT_TRIES = 10;

/**
 * Whether the gateway refused a request because the account already runs as
 * many as it may. A spent quota is a 429 too, but waiting does not lift it; the
 * playground's refusal has no code of its own, so its sentence tells them apart
 * (`_playground_slot` in `serving/servers/routers/playground.py`).
 */
export function isConcurrencyLimit(error: unknown): boolean {
  return (
    error instanceof APIError &&
    error.statusCode === 429 &&
    /too many concurrent requests/i.test(error.message)
  );
}

function pause(ms: number, signal: AbortSignal): Promise<void> {
  return new Promise((resolve, reject) => {
    const stop = () => {
      clearTimeout(timer);
      reject(new DOMException('Stopped while waiting for a slot.', 'AbortError'));
    };
    const timer = setTimeout(() => {
      signal.removeEventListener('abort', stop);
      resolve();
    }, ms);
    if (signal.aborted) stop();
    else signal.addEventListener('abort', stop, { once: true });
  });
}

/**
 * Send turn `id`, and send it again when a slot frees up if the account's
 * concurrency cap refused it. While other turns of the page hold slots it waits
 * for one of them to end, asking again now and then; with none, it tries for a
 * few seconds and then gives up with the refusal. Only a refusal takes `id` out
 * of `slots.held` here: the caller drops it, and counts it as freed, when the
 * turn ends, however it ends.
 */
export async function sendWhenSlotFrees<T>(
  slots: Slots,
  id: string,
  signal: AbortSignal,
  send: () => Promise<T>,
  onWait: () => void,
): Promise<T> {
  let tries = 0;
  for (;;) {
    // Read before sending: a slot freed while the refusal travels still counts.
    const freed = slots.freed;
    slots.held.add(id);
    try {
      return await send();
    } catch (error) {
      if (!isConcurrencyLimit(error)) throw error;
      slots.held.delete(id);
      if (slots.held.size === 0 && ++tries >= SLOT_TRIES) throw error;
    }
    onWait();
    let waited = 0;
    do {
      await pause(SLOT_RETRY_MS, signal);
      waited += SLOT_RETRY_MS;
    } while (slots.held.size > 0 && slots.freed === freed && waited < SLOT_RECHECK_MS);
  }
}

/** A Markdown table cell: one line, with nothing in it that ends the cell. */
function cell(text: string): string {
  return text.trim().replace(/\\/g, '\\\\').replace(/\|/g, '\\|').replace(/\r?\n/g, '<br>');
}

function answerText(reply: Message): string {
  if (reply.status === 'error') {
    return [reply.content, `Error: ${reply.error}`].filter(Boolean).join('\n');
  }
  if (reply.status === 'aborted') return [reply.content, '(stopped)'].filter(Boolean).join('\n');
  return reply.content;
}

/** The comparison as a Markdown table: a row per answer, in the order asked. */
export function comparisonTable(
  columns: CompareColumn[],
  formatCost: (cost: Message['cost']) => string,
): string {
  const turns = columns.map(({ messages }) =>
    messages.flatMap((message, index) =>
      message.role === 'assistant' ? [{ prompt: messages[index - 1], reply: message }] : [],
    ),
  );
  // Lined up from the last round: a column added later joined at the latest question.
  const rounds = Math.max(0, ...turns.map((column) => column.length));
  const rows = Array.from({ length: rounds }).flatMap((_, round) =>
    turns.flatMap((column) => {
      const entry = column[round - rounds + column.length];
      if (!entry) return [];
      const { prompt, reply } = entry;
      return [
        [
          prompt?.content ?? '',
          reply.modelName || reply.modelId || '',
          answerText(reply),
          reply.ttftMs != null ? `${reply.ttftMs} ms` : '—',
          decodeRate(reply)?.toFixed(1) ?? '—',
          reply.promptTokens?.toString() ?? '—',
          reply.completionTokens?.toString() ?? '—',
          formatCost(reply.cost),
        ],
      ];
    }),
  );
  const header = [
    'Prompt',
    'Model',
    'Answer',
    'First token',
    'Tokens/s',
    'Input tokens',
    'Output tokens',
    'Cost',
  ];
  return [header, header.map(() => '---'), ...rows.map((row) => row.map(cell))]
    .map((row) => `| ${row.join(' | ')} |`)
    .join('\n');
}
